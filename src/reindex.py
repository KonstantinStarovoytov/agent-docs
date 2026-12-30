"""Incremental re-index: fetch every source page, re-embed only what changed.

Runs from a daily GitHub Actions cron. The manifest under `data/` remembers a
fingerprint per page, so a run where nothing changed costs a few HTTP requests
and no embeddings. New pages pass a quality gate (flagged ones are
quarantined), vanished pages are deleted unless a vendor's index looks broken,
and every run writes a readable change report.
"""

import argparse
import hashlib
import re
import statistics
import sys
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Protocol

from langchain_core.documents import Document
from qdrant_client import QdrantClient, models

from src.config import settings
from src.ingestion.chunker import chunk_document
from src.ingestion.decisions import load_decisions, render_issue
from src.ingestion.ingest import (
    ensure_hybrid_collection,
    get_hybrid_vector_store,
    get_qdrant_client,
)
from src.ingestion import report as rep
from src.ingestion.gate import PageReview, gate_page, review_page
from src.ingestion.loader import LoadResult, load_all_sources
from src.ingestion.manifest import (
    Manifest,
    ManifestEntry,
    load_manifest,
    manifest_path,
    save_manifest,
)
from src.ingestion.snapshots import SnapshotStore, snapshot_collection
from src.ingestion.sources import SOURCES
from src.models import SourceDocument
from src.service.core import META_COLLECTION, meta_point_id

SMOKE_K = 10
REMOVAL_GUARD = 0.10
SHRINK_GUARD = 0.5
FETCH_FAILURE_GUARD = 0.10


@dataclass(frozen=True, slots=True)
class Plan:
    added: list[SourceDocument]
    changed: list[SourceDocument]
    unchanged: list[str]
    missing: list[str]

    @property
    def to_index(self) -> list[SourceDocument]:
        return [*self.added, *self.changed]


def fingerprint(content: str) -> str:
    """Hash of the markdown with cosmetic differences removed.

    CRLF and trailing spaces change between CDN nodes and deploys; they must
    not trigger a re-embed. The chunker's own logic version is folded in, so
    a cleaning-rule or contextual-prefix change invalidates every stored
    fingerprint and the next run re-embeds everything, even though the
    fetched source markdown is unchanged. Read lazily (not import-time) so
    tests can monkeypatch it.
    """
    from src.ingestion.chunker import CHUNKER_VERSION

    lines = (line.rstrip() for line in content.replace("\r\n", "\n").split("\n"))
    normalized = CHUNKER_VERSION + "\n" + "\n".join(lines)
    return hashlib.sha256(normalized.encode()).hexdigest()


def diff(manifest: Manifest, documents: list[SourceDocument]) -> Plan:
    added: list[SourceDocument] = []
    changed: list[SourceDocument] = []
    unchanged: list[str] = []
    seen: set[str] = set()
    for document in documents:
        seen.add(document.url)
        entry = manifest.documents.get(document.url)
        if entry is None:
            added.append(document)
        elif (
            entry.status == "quarantined"
            and entry.sha256 == fingerprint(document.content)
            and document.url not in allowed_urls()
        ):
            unchanged.append(document.url)
        elif entry.status == "quarantined":
            added.append(document)
        elif entry.sha256 != fingerprint(document.content):
            changed.append(document)
        else:
            unchanged.append(document.url)
    missing = sorted(url for url in manifest.documents if url not in seen)
    return Plan(added=added, changed=changed, unchanged=unchanged, missing=missing)


@dataclass(frozen=True, slots=True)
class RemovalDecision:
    delete: list[str]
    blocked: dict[str, str]


def decide_removals(
    manifest: Manifest,
    missing: list[str],
    load: LoadResult,
    product_of: dict[str, str],
    *,
    prune: bool = False,
) -> RemovalDecision:
    """Delete vanished pages, unless a vendor's index looks broken.

    `prune` is the owner's word that the pages are meant to go.
    """
    gone = [u for u in missing if u not in load.failures]
    if prune:
        return RemovalDecision(delete=sorted(gone), blocked={})
    indexed: dict[str, int] = {}
    for url, entry in manifest.documents.items():
        if entry.status == "indexed":
            product = product_of.get(url, "")
            indexed[product] = indexed.get(product, 0) + 1
    by_product: dict[str, list[str]] = {}
    for url in gone:
        by_product.setdefault(product_of.get(url, ""), []).append(url)
    delete: list[str] = []
    blocked: dict[str, str] = {}
    for product, urls in by_product.items():
        before = indexed.get(product, 0)
        listed = load.listed.get(product, 0)
        if before and listed < before * SHRINK_GUARD:
            blocked[product] = f"llms.txt lists {listed} pages, was {before}"
        elif before and len(urls) > before * REMOVAL_GUARD:
            blocked[product] = f"{len(urls)} of {before} pages would be removed"
        else:
            delete.extend(urls)
    return RemovalDecision(delete=sorted(delete), blocked=blocked)


DUPLICATE_RE = re.compile(r"duplicate of (\S+?)(?:;|$)")


def freed_duplicates(
    manifest: Manifest, unchanged: list[str], going: set[str]
) -> set[str]:
    """Pages quarantined as copies of a page that is no longer indexed.

    Their own text has not changed, so `diff` alone would never send them back
    to the gate, and a moved page would be lost once its old address goes.
    """
    freed: set[str] = set()
    for url in unchanged:
        entry = manifest.documents[url]
        match = DUPLICATE_RE.search(entry.reason)
        if entry.status != "quarantined" or match is None:
            continue
        original = manifest.documents.get(match.group(1))
        if original is None or original.status != "indexed" or match.group(1) in going:
            freed.add(url)
    return freed


def failing_vendors(load: LoadResult) -> dict[str, str]:
    failed: dict[str, int] = {}
    for product in load.failed_products.values():
        failed[product] = failed.get(product, 0) + 1
    return {
        product: f"{n} of {load.listed[product]} pages failed to fetch"
        for product, n in failed.items()
        if n > load.listed.get(product, 0) * FETCH_FAILURE_GUARD
    }


def orphans(indexed_sources: set[str], documents: list[SourceDocument]) -> list[str]:
    """Sources still in the index that no config selects any more."""
    fetched = {document.url for document in documents}
    return sorted(indexed_sources - fetched)


class Snapshots(Protocol):
    def get(self, url: str) -> str | None: ...
    def put(self, document: SourceDocument, sha256: str, summary: str = "") -> None: ...
    def delete(self, url: str) -> None: ...
    def all_texts(self) -> dict[str, str]: ...


@dataclass
class Deps:
    load: Callable[[], LoadResult]
    snapshots: Snapshots
    delete_source: Callable[[str], None]
    add_chunks: Callable[[list[Document]], None]
    product_of: Callable[[], dict[str, str]]
    review: Callable[[str], PageReview] | None = None
    summarize: Callable[[str], str] | None = None


@dataclass(frozen=True, slots=True)
class RunResult:
    manifest: Manifest
    report: rep.ChangeReport
    exit_code: int
    # Address -> product of the pages indexed before the run; the feed takes
    # the product of a removed page from it.
    product_of: dict[str, str]


def allowed_urls() -> set[str]:
    """`allow` in sources.py plus the pages the owner ticked "Index" for."""
    ticked = {url for url, d in load_decisions().items() if d.decision == "allow"}
    return {url for config in SOURCES for url in config.allow} | ticked


def _medians(manifest: Manifest, product_of: dict[str, str]) -> dict[str, float]:
    per: dict[str, list[int]] = {}
    for url, entry in manifest.documents.items():
        if entry.status == "indexed":
            per.setdefault(product_of.get(url, ""), []).append(entry.chunks)
    return {p: float(statistics.median(c)) for p, c in per.items()}


def run(
    manifest: Manifest,
    deps: Deps,
    *,
    today: date,
    dry_run: bool = False,
    gate_report_only: bool = False,
    prune: bool = False,
) -> RunResult:
    load = deps.load()
    plan = diff(manifest, load.documents)
    product_of = deps.product_of()
    removals = decide_removals(manifest, plan.missing, load, product_of, prune=prune)
    going = set(removals.delete)
    freed = freed_duplicates(manifest, plan.unchanged, going)
    if freed:
        plan = replace(
            plan,
            added=[*plan.added, *(d for d in load.documents if d.url in freed)],
            unchanged=[u for u in plan.unchanged if u not in freed],
        )
    broken = failing_vendors(load)
    documents = dict(manifest.documents)
    medians = _medians(manifest, product_of)
    # A page leaving in this run is not an original to be a duplicate of.
    indexed_texts = {
        url: text
        for url, text in (deps.snapshots.all_texts() if plan.added else {}).items()
        if url not in going
    }
    allowed = allowed_urls()
    declined = {
        url: d for url, d in load_decisions().items() if d.decision == "decline"
    }
    report = rep.ChangeReport(
        day=today.isoformat(),
        added=[],
        removed=[],
        changed=[],
        quarantined=[],
        fetch_failures=dict(load.failures),
        blocked={**removals.blocked, **broken},
        initial_build=not manifest.documents,
    )
    summaries = 0

    def index(document: SourceDocument, entry_summary: str) -> None:
        chunks = chunk_document(document)
        sha = fingerprint(document.content)
        if not dry_run:
            deps.delete_source(document.url)
            deps.add_chunks(chunks)
            deps.snapshots.put(document, sha, entry_summary)
        documents[document.url] = ManifestEntry(
            sha256=sha, chunks=len(chunks), title=document.title, summary=entry_summary
        )

    for document in plan.added:
        chunks = chunk_document(document)
        line = rep.PageLine(document.url, document.title, document.product)
        if document.url in allowed:
            index(document, "")
            report.added.append(line)
            continue
        try:
            verdict = gate_page(
                document,
                len(chunks),
                medians.get(document.product, float(len(chunks))),
                indexed_texts,
                review=deps.review,
            )
        except Exception as error:  # fail closed; no manifest entry, so it retries
            print(f"  gate failed for {document.url}: {type(error).__name__}")
            report.quarantined.append(
                rep.QuarantineLine(
                    document.url,
                    document.title,
                    document.product,
                    "",
                    [f"review failed: {type(error).__name__}"],
                )
            )
            continue
        line.summary = verdict.summary
        reasons = list(verdict.reasons)
        decision = declined.get(document.url)
        if decision is not None:
            # Changed since the owner declined it: back to the owner, not the gate.
            reasons.append(f"declined on {decision.date}; the page has changed since")
        keep = verdict.keep and decision is None
        if keep or gate_report_only:
            index(document, verdict.summary)
            report.added.append(line)
        if not keep:
            report.quarantined.append(
                rep.QuarantineLine(
                    document.url,
                    document.title,
                    document.product,
                    verdict.summary,
                    reasons,
                )
            )
            if not gate_report_only:
                documents[document.url] = ManifestEntry(
                    sha256=fingerprint(document.content),
                    chunks=0,
                    title=document.title,
                    status="quarantined",
                    reason="; ".join(reasons),
                    summary=verdict.summary,
                )

    for document in plan.changed:
        old = deps.snapshots.get(document.url)
        line = rep.ChangedLine(document.url, document.title, document.product)
        if old is not None:
            line.diff = rep.section_diff(old, document.content)
            if line.diff.significant and summaries < rep.MAX_CHANGE_SUMMARIES:
                summaries += 1
                try:
                    line.summary = rep.summarize_change(
                        document.title, old, document.content, summarize=deps.summarize
                    )
                except Exception as error:
                    print(
                        f"  summary failed for {document.url}: {type(error).__name__}"
                    )
        index(document, documents[document.url].summary)
        report.changed.append(line)

    # Pages indexed before the snapshot store existed have no snapshot, and
    # find_pages / read_section read pages from it. Fill those in place; the
    # index itself is untouched, so nothing is re-embedded.
    if not dry_run and plan.unchanged:
        have = set(deps.snapshots.all_texts())
        by_url = {document.url: document for document in load.documents}
        for url in plan.unchanged:
            entry = documents.get(url)
            if url in have or entry is None or entry.status != "indexed":
                continue
            deps.snapshots.put(by_url[url], entry.sha256, entry.summary)
            print(f"  snapshot filled {url}")

    for url in removals.delete:
        if not dry_run:
            deps.delete_source(url)
            deps.snapshots.delete(url)
        documents.pop(url, None)
        report.removed.append(url)

    indexed_at = (
        today.isoformat() if (plan.to_index or removals.delete) else manifest.indexed_at
    )
    code = 4 if broken else 3 if removals.blocked else 0
    return RunResult(
        Manifest(indexed_at=indexed_at, documents=documents), report, code, product_of
    )


def _matches_expected(hit: dict[str, str], expected: dict[str, str]) -> bool:
    """Return whether a search hit satisfies one expected retrieval target."""
    if hit.get("vendor") != expected["vendor"]:
        return False

    source_contains = expected.get("source_contains")
    if source_contains and source_contains not in hit.get("source", ""):
        return False

    title = expected.get("title")
    if title and title != hit.get("title", ""):
        return False

    heading_contains = expected.get("heading_contains")
    if heading_contains:
        headings = " > ".join(
            hit.get(key, "") for key in ("h1", "h2", "h3") if hit.get(key)
        )
        if heading_contains.lower() not in headings.lower():
            return False

    return True


def smoke_failures(
    intents: list[dict[str, Any]],
    search: Callable[[str], list[dict[str, str]]],
) -> list[str]:
    """Intent ids with no relevant section among the top hits.

    `relevant` lists alternatives; one hit matching any of them is enough, the
    same hit@k rule the retrieval evals use.
    """
    failures: list[str] = []
    for intent in intents:
        hits = search(intent["variants"]["clean_en"])
        if not any(
            _matches_expected(hit, expected)
            for hit in hits
            for expected in intent["relevant"]
        ):
            failures.append(intent["id"])
    return failures


# --- wiring against the real index ------------------------------------------

# Qdrant refuses to filter on a payload key without an index. These are the
# keys the service filters on (vendor scope) and the re-index deletes by.
FILTERED_KEYS = ("metadata.source", "metadata.vendor")


def ensure_payload_indexes(client: QdrantClient, collection: str) -> None:
    """Idempotent: Qdrant accepts creating an index that already exists."""
    for key in FILTERED_KEYS:
        client.create_payload_index(
            collection_name=collection,
            field_name=key,
            field_schema=models.PayloadSchemaType.KEYWORD,
        )


def _delete_source(url: str) -> None:
    client = get_qdrant_client()
    try:
        client.delete(
            collection_name=settings.qdrant_hybrid_collection,
            points_selector=models.FilterSelector(
                filter=models.Filter(
                    must=[
                        models.FieldCondition(
                            key="metadata.source", match=models.MatchValue(value=url)
                        )
                    ]
                )
            ),
        )
    finally:
        client.close()


def _add_chunks(chunks: list[Document]) -> None:
    get_hybrid_vector_store().add_documents(chunks)


def _indexed_sources() -> set[str]:
    """Every distinct `metadata.source` in the hybrid collection."""
    client = get_qdrant_client()
    sources: set[str] = set()
    try:
        offset = None
        while True:
            points, offset = client.scroll(
                settings.qdrant_hybrid_collection,
                limit=256,
                offset=offset,
                with_payload=["metadata.source"],
                with_vectors=False,
            )
            for point in points:
                payload = point.payload or {}
                source = payload.get("metadata", {}).get("source")
                if source:
                    sources.add(str(source))
            if offset is None:
                return sources
    finally:
        client.close()


def touch_index(client: QdrantClient, collection: str) -> int:
    """One cheap read per run, whether or not anything changed.

    Qdrant Cloud suspends a free cluster after a week without requests and
    deletes it after four. A run where no page changed used to make no Qdrant
    call at all, and /health deliberately never does; a quiet week would
    suspend the index while the manifest still said everything was indexed.
    """
    return int(client.count(collection).count)


def write_meta(manifest: Manifest, collection: str) -> None:
    """One point the service reads to report when the index was built."""
    client = get_qdrant_client()
    try:
        if not client.collection_exists(META_COLLECTION):
            client.create_collection(
                META_COLLECTION,
                vectors_config=models.VectorParams(
                    size=1, distance=models.Distance.DOT
                ),
            )
        client.upsert(
            META_COLLECTION,
            points=[
                models.PointStruct(
                    id=meta_point_id(collection),
                    vector=[0.0],
                    payload={
                        "collection": collection,
                        "indexed_at": manifest.indexed_at,
                        "document_count": len(manifest.documents),
                        "written_at": datetime.now(UTC).isoformat(),
                    },
                )
            ],
        )
    finally:
        client.close()


def _search(query: str) -> list[dict[str, str]]:
    from src.rag.retriever import search_hybrid

    return [
        {
            "vendor": str(r.document.metadata.get("vendor", "")),
            "source": str(r.document.metadata.get("source", "")),
            "title": str(r.document.metadata.get("title", "")),
            "h1": str(r.document.metadata.get("h1", "")),
            "h2": str(r.document.metadata.get("h2", "")),
            "h3": str(r.document.metadata.get("h3", "")),
        }
        for r in search_hybrid(query=query, k=SMOKE_K)
    ]


class _EmptySnapshots:
    """Read-only stand-in so a dry run never creates the snapshot collection."""

    def get(self, url: str) -> str | None:
        return None

    def put(self, document: SourceDocument, sha256: str, summary: str = "") -> None:
        pass

    def delete(self, url: str) -> None:
        pass

    def all_texts(self) -> dict[str, str]:
        return {}


def _snapshot_store(client: QdrantClient, collection: str, dry_run: bool) -> Snapshots:
    if dry_run and not client.collection_exists(collection):
        return _EmptySnapshots()
    return SnapshotStore(client, collection)


def backfill_summaries(manifest: Manifest, store: SnapshotStore) -> int:
    """Copy the gate's page summaries into the stored pages (payload only).

    The service reads them from Qdrant at runtime: data/ is not in the image.
    """
    return store.set_summaries(
        {
            url: entry.summary
            for url, entry in manifest.documents.items()
            if entry.status == "indexed"
        }
    )


def generate_missing_summaries(
    manifest: Manifest,
    store: SnapshotStore,
    review: Callable[[str], PageReview] | None = None,
) -> tuple[Manifest, int]:
    """Write a one-sentence description for indexed pages that have none.

    Pages indexed before the page gate existed carry no summary. Each gets one
    short gate review of its stored markdown; only the review's `summary` is
    kept, so status and quarantine are never touched. The summary goes into
    the manifest entry and the snapshot payload; nothing is re-embedded. A page
    whose review fails is left empty for the next run.
    """
    missing = [
        url
        for url, entry in sorted(manifest.documents.items())
        if entry.status == "indexed" and not entry.summary.strip()
    ]
    stored = store.pages(missing) if missing else {}
    summaries: dict[str, str] = {}
    for url in missing:
        page = stored.get(url)
        if page is None:
            continue
        document = SourceDocument(
            title=page.title or manifest.documents[url].title,
            content=page.markdown,
            url=url,
            vendor="",
            product=page.product,
        )
        try:
            summary = review_page(document, review).summary.strip()
        except Exception as error:  # one bad page must not lose the others
            print(f"  summary failed for {url}: {type(error).__name__}")
            continue
        if summary:
            summaries[url] = summary
    store.set_summaries(summaries)
    documents = {
        url: replace(entry, summary=summaries[url]) if url in summaries else entry
        for url, entry in manifest.documents.items()
    }
    return replace(manifest, documents=documents), len(summaries)


def _product_of() -> dict[str, str]:
    """URL -> product for every page in the hybrid collection."""
    client = get_qdrant_client()
    products: dict[str, str] = {}
    try:
        offset = None
        while True:
            points, offset = client.scroll(
                settings.qdrant_hybrid_collection,
                limit=256,
                offset=offset,
                with_payload=["metadata.source", "metadata.product"],
                with_vectors=False,
            )
            for p in points:
                meta = (p.payload or {}).get("metadata", {})
                if meta.get("source"):
                    products[str(meta["source"])] = str(meta.get("product", ""))
            if offset is None:
                return products
    finally:
        client.close()


def update_feed(path: Path, result: RunResult) -> None:
    """Add this run's day to the feed and move `checked` to it, also when
    nothing changed, so a reader can tell a quiet day from a dead reindex."""
    old = rep.read_feed(path)
    if path.exists() and not rep.is_feed(old):
        print(f"feed: {path} is not a feed; starting a new one")
    day = rep.feed_day(result.report, result.product_of)
    rep.write_feed(path, rep.merge_feed(old, day, result.report.day))


def main(argv: list[str] | None = None) -> int:
    from evals.seed_query_transform_dataset import INTENTS

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--prune",
        action="store_true",
        help=(
            "Also delete indexed pages no source config selects, however many: "
            "this confirms a removal the guard blocked."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "Fetch, select, gate and report to --out without writing to Qdrant, "
            "the manifest or reports/."
        ),
    )
    parser.add_argument(
        "--gate-report-only",
        action="store_true",
        help="Index flagged pages anyway but list them (initial build).",
    )
    parser.add_argument(
        "--out", default=".", help="Where report.md and quarantine.md go."
    )
    parser.add_argument(
        "--feed",
        type=Path,
        help=(
            "Also write the changes as a feed for programs to this JSON file "
            "(the production index only). Never in a dry run."
        ),
    )
    parser.add_argument(
        "--backfill-summaries",
        action="store_true",
        help=(
            "Only copy manifest summaries into the stored pages' payloads "
            "(no fetch, no embedding), then exit."
        ),
    )
    parser.add_argument(
        "--generate-missing-summaries",
        action="store_true",
        help=(
            "Only write a one-sentence description for indexed pages that have "
            "none (one short LLM call each, from the stored page; no fetch, no "
            "embedding), then exit."
        ),
    )
    args = parser.parse_args(argv)

    collection = settings.qdrant_hybrid_collection
    path = manifest_path(collection)
    manifest = load_manifest(path)
    client = get_qdrant_client()
    if args.backfill_summaries:
        try:
            pages = SnapshotStore(client, snapshot_collection(collection), create=False)
            updated = backfill_summaries(manifest, pages)
        finally:
            client.close()
        print(f"{snapshot_collection(collection)}: {updated} page summaries written")
        return 0
    if args.generate_missing_summaries:
        try:
            pages = SnapshotStore(client, snapshot_collection(collection), create=False)
            manifest, updated = generate_missing_summaries(manifest, pages)
        finally:
            client.close()
        if updated:
            save_manifest(manifest, path)
        print(f"{snapshot_collection(collection)}: {updated} page summaries generated")
        return 0
    try:
        if not args.dry_run and ensure_hybrid_collection(client, collection):
            print(f"created {collection} (sparse modifier: IDF)")
        print(f"index points: {touch_index(client, collection)}")
        if not args.dry_run:
            ensure_payload_indexes(client, collection)
        store = _snapshot_store(client, snapshot_collection(collection), args.dry_run)
        loaded = load_all_sources()  # fetched once, shared by run and prune
        deps = Deps(
            load=lambda: loaded,
            snapshots=store,
            delete_source=_delete_source,
            add_chunks=_add_chunks,
            product_of=_product_of,
        )
        result = run(
            manifest,
            deps,
            today=datetime.now(UTC).date(),
            dry_run=args.dry_run,
            gate_report_only=args.gate_report_only,
            prune=args.prune,
        )
        if args.prune and not args.dry_run:
            # Pages in the index the manifest does not know. One that only
            # failed to fetch today is still wanted.
            for url in orphans(_indexed_sources(), loaded.documents):
                if url in loaded.failures:
                    continue
                print(f"  prune {url}")
                _delete_source(url)
                store.delete(url)
                result.manifest.documents.pop(url, None)
    finally:
        client.close()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    text = rep.render_report(result.report)
    (out / "report.md").write_text(text)
    if result.report.quarantined and not args.gate_report_only:
        (out / "quarantine.md").write_text(
            rep.render_quarantine_issue(result.report.quarantined)
        )
    print(text)
    if args.dry_run:
        return result.exit_code
    save_manifest(result.manifest, path)
    (out / "review-issue.md").write_text(
        render_issue(result.manifest.documents, load_decisions())
    )
    if not result.report.empty():
        daily = Path("reports/docs-changes") / f"{result.report.day}.md"
        daily.parent.mkdir(parents=True, exist_ok=True)
        daily.write_text(text)
    if args.feed is not None:
        try:
            update_feed(args.feed, result)
        except Exception as error:  # the feed is extra; the run's own work goes on
            print(f"feed: not written ({type(error).__name__})")
    if result.manifest.indexed_at != manifest.indexed_at:
        write_meta(result.manifest, collection)
        failures = smoke_failures(INTENTS, _search)
        if failures:
            print(f"SMOKE FAILED: expected page missing from top hits for {failures}")
            return 1
    return result.exit_code


if __name__ == "__main__":
    sys.exit(main())
