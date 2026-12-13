"""Search evaluation: is a known source passage in the top results? (STORY-10.2)

Usage:
    uv run python -m document_store.bench.search <query-set.toml> [--modes hybrid,keyword]

The query set (STORY-10.1) is case material and lives outside the repository.
Each query names one or more passages that answer it, by source file and,
optionally, page:

    [[query]]
    id = "q01"
    text = "When was the access issue first raised?"

    [[query.passage]]
    source = "correspondence/2023-04-12 letter.pdf"   # path under originals/
    page = 2                                          # optional, 1-based

A query passes in a mode when a chunk matching any of its passages is among
the top `top_k` results. A chunk matches a passage when it belongs to a
document of that source file and, if a page is given, its page range covers
that page. Without a page (emails, Word documents), any chunk of the
document matches.

A passage whose source file is not in the database makes the query
unresolved: it is reported separately and not counted, so a mistake in the
query set is not mistaken for a search failure.

Privacy: query text goes to the console and the results files only, never
to the log.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import sqlite3
import statistics
import sys
import tomllib
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from time import perf_counter

from document_store.config import ConfigError, load_settings
from document_store.db.connection import connect
from document_store.db.vector import vector_table_name
from document_store.gateway import GatewayClient, GatewayError
from document_store.logs import configure_console
from document_store.search.service import (
    MODE_KEYWORD,
    MODES,
    QueryEmbedder,
    SearchError,
    SearchResult,
    VectorSettings,
    search,
)

log = logging.getLogger(__name__)

DEFAULT_TOP_K = 5
# Results inspected per query to report where a missed passage ranked.
DEFAULT_DEPTH = 50

EXIT_OK = 0
EXIT_RUN_FAILED = 1
EXIT_CONFIG_ERROR = 2


class QuerySetError(ValueError):
    """The query set file is missing or malformed. str() names the problem."""


@dataclass(frozen=True)
class Passage:
    source: str
    page: int | None = None


@dataclass(frozen=True)
class EvalQuery:
    id: str
    text: str
    passages: tuple[Passage, ...]


@dataclass(frozen=True)
class Target:
    """A passage resolved to the documents it can be found in."""

    document_ids: frozenset[int]
    page: int | None


@dataclass(frozen=True)
class ResolvedQuery:
    query: EvalQuery
    targets: tuple[Target, ...] = ()
    error: str | None = None


@dataclass(frozen=True)
class QueryOutcome:
    query_id: str
    mode: str
    rank: int | None  # 1-based rank of the first matching chunk within depth
    passed: bool
    seconds: float


@dataclass(frozen=True)
class ModeSummary:
    mode: str
    queries: int
    passed: int
    pass_rate: float
    mean_reciprocal_rank: float
    seconds_per_query: float


@dataclass
class EvaluationReport:
    top_k: int
    depth: int
    summaries: list[ModeSummary]
    outcomes: list[QueryOutcome]
    unresolved: list[tuple[str, str]] = field(default_factory=list)

    def failures(self) -> list[QueryOutcome]:
        return [outcome for outcome in self.outcomes if not outcome.passed]


# -- Query set ----------------------------------------------------------------


def _parse_passage(query_id: str, raw: object) -> Passage:
    if not isinstance(raw, dict):
        raise QuerySetError(f"query {query_id}: each passage must be a table")
    unknown = set(raw) - {"source", "page"}
    if unknown:
        raise QuerySetError(f"query {query_id}: unknown passage key(s): {', '.join(sorted(unknown))}")
    source = raw.get("source")
    if not isinstance(source, str) or not source.strip():
        raise QuerySetError(f"query {query_id}: passage needs a source path")
    page = raw.get("page")
    if page is not None and (isinstance(page, bool) or not isinstance(page, int) or page < 1):
        raise QuerySetError(f"query {query_id}: page must be a positive integer")
    return Passage(source=source.strip(), page=page)


def parse_query_set(raw: dict[str, object]) -> list[EvalQuery]:
    """Validate a parsed query set and return its queries in file order."""
    entries = raw.get("query")
    if not isinstance(entries, list) or not entries:
        raise QuerySetError("query set has no [[query]] entries")
    queries: list[EvalQuery] = []
    seen: set[str] = set()
    for number, entry in enumerate(entries, start=1):
        if not isinstance(entry, dict):
            raise QuerySetError(f"query {number} must be a table")
        query_id = entry.get("id")
        if not isinstance(query_id, str) or not query_id.strip():
            raise QuerySetError(f"query {number} needs an id")
        query_id = query_id.strip()
        if query_id in seen:
            raise QuerySetError(f"duplicate query id: {query_id}")
        seen.add(query_id)
        unknown = set(entry) - {"id", "text", "passage"}
        if unknown:
            raise QuerySetError(f"query {query_id}: unknown key(s): {', '.join(sorted(unknown))}")
        text = entry.get("text")
        if not isinstance(text, str) or not text.strip():
            raise QuerySetError(f"query {query_id} needs text")
        passages = entry.get("passage")
        if not isinstance(passages, list) or not passages:
            raise QuerySetError(f"query {query_id} needs at least one [[query.passage]]")
        queries.append(
            EvalQuery(
                id=query_id,
                text=text.strip(),
                passages=tuple(_parse_passage(query_id, p) for p in passages),
            )
        )
    return queries


def load_query_set(path: Path) -> list[EvalQuery]:
    if not path.is_file():
        raise QuerySetError(f"query set not found: {path}")
    try:
        with path.open("rb") as fh:
            raw = tomllib.load(fh)
    except tomllib.TOMLDecodeError as exc:
        raise QuerySetError(f"malformed query set {path}: {exc}") from exc
    return parse_query_set(raw)


# -- Resolving passages ---------------------------------------------------------


def _source_file_ids(conn: sqlite3.Connection, originals: Path, source: str) -> set[int]:
    """Source files recorded at originals/<source>.

    Locations are stored as the path ingestion was given, so an exact match
    is tried first, then a match on trailing path components.
    """
    exact = {str(originals / source), str((originals / source).resolve())}
    rows = conn.execute(
        f"SELECT source_file_id FROM source_file_location "
        f"WHERE path IN ({', '.join('?' for _ in exact)})",
        sorted(exact),
    ).fetchall()
    if rows:
        return {row["source_file_id"] for row in rows}
    wanted = PurePosixPath(source.replace("\\", "/")).parts
    found: set[int] = set()
    for row in conn.execute("SELECT source_file_id, path FROM source_file_location"):
        parts = PurePosixPath(row["path"].replace("\\", "/")).parts
        if parts[-len(wanted) :] == wanted:
            found.add(row["source_file_id"])
    return found


def resolve_query(conn: sqlite3.Connection, originals: Path, query: EvalQuery) -> ResolvedQuery:
    """Map each passage to the documents of its source file."""
    targets: list[Target] = []
    for passage in query.passages:
        file_ids = _source_file_ids(conn, originals, passage.source)
        if not file_ids:
            return ResolvedQuery(query, error=f"source not in database: {passage.source}")
        if len(file_ids) > 1:
            return ResolvedQuery(
                query, error=f"source matches {len(file_ids)} files; give more of its path: {passage.source}"
            )
        rows = conn.execute(
            "SELECT id FROM document WHERE source_file_id = ?", (next(iter(file_ids)),)
        ).fetchall()
        if not rows:
            return ResolvedQuery(query, error=f"source has no document: {passage.source}")
        targets.append(Target(frozenset(row["id"] for row in rows), passage.page))
    return ResolvedQuery(query, targets=tuple(targets))


def matches(result: SearchResult, target: Target) -> bool:
    if result.document_id not in target.document_ids:
        return False
    if target.page is None:
        return True
    if result.page_start is None:
        return False
    page_end = result.page_end if result.page_end is not None else result.page_start
    return result.page_start <= target.page <= page_end


def first_match_rank(results: Sequence[SearchResult], targets: Sequence[Target]) -> int | None:
    for rank, result in enumerate(results, start=1):
        if any(matches(result, target) for target in targets):
            return rank
    return None


# -- Evaluation ---------------------------------------------------------------


def _summarise(mode: str, outcomes: list[QueryOutcome]) -> ModeSummary:
    if not outcomes:
        return ModeSummary(mode, 0, 0, 0.0, 0.0, 0.0)
    passed = sum(outcome.passed for outcome in outcomes)
    return ModeSummary(
        mode=mode,
        queries=len(outcomes),
        passed=passed,
        pass_rate=passed / len(outcomes),
        mean_reciprocal_rank=statistics.fmean(
            1.0 / outcome.rank if outcome.rank else 0.0 for outcome in outcomes
        ),
        seconds_per_query=statistics.fmean(outcome.seconds for outcome in outcomes),
    )


def evaluate(
    conn: sqlite3.Connection,
    queries: Sequence[ResolvedQuery],
    modes: Sequence[str],
    *,
    embedder: QueryEmbedder | None = None,
    vector: VectorSettings | None = None,
    top_k: int = DEFAULT_TOP_K,
    depth: int = DEFAULT_DEPTH,
) -> EvaluationReport:
    """Run every resolved query in every mode.

    Results are fetched `depth` deep with `depth` candidates per retriever,
    so the top `top_k` are those an ordinary search with the default 50
    candidates would return.

    Raises:
        SearchError, GatewayError: from a vector mode (see search.vector_ranking).
    """
    if top_k < 1 or depth < top_k:
        raise ValueError("top_k must be positive and depth at least top_k")
    resolved = [q for q in queries if q.error is None]
    outcomes: list[QueryOutcome] = []
    for mode in modes:
        uses_vector = mode != MODE_KEYWORD
        for item in resolved:
            start = perf_counter()
            results = search(
                conn,
                item.query.text,
                mode=mode,
                limit=depth,
                candidates=depth,
                embedder=embedder if uses_vector else None,
                vector=vector if uses_vector else None,
            )
            elapsed = perf_counter() - start
            rank = first_match_rank(results, item.targets)
            outcomes.append(
                QueryOutcome(
                    query_id=item.query.id,
                    mode=mode,
                    rank=rank,
                    passed=rank is not None and rank <= top_k,
                    seconds=elapsed,
                )
            )
        log.debug("search evaluation mode=%s queries=%d", mode, len(resolved))
    summaries = [_summarise(mode, [o for o in outcomes if o.mode == mode]) for mode in modes]
    return EvaluationReport(
        top_k=top_k,
        depth=depth,
        summaries=summaries,
        outcomes=outcomes,
        unresolved=[(q.query.id, q.error) for q in queries if q.error is not None],
    )


# -- Reporting ----------------------------------------------------------------


def _cell(text: str) -> str:
    return " ".join(text.split()).replace("|", "\\|")


def render_markdown(
    report: EvaluationReport, queries: Sequence[EvalQuery], run: dict[str, object]
) -> str:
    text_by_id = {query.id: query.text for query in queries}
    lines = ["# Search evaluation results", ""]
    lines.append(", ".join(f"{key}: {value}" for key, value in run.items()))
    lines.append("")
    lines.append(
        f"| Mode | Queries | Passed (top {report.top_k}) | Pass rate | MRR@{report.depth} "
        "| Seconds per query |"
    )
    lines.append("|---|---|---|---|---|---|")
    for s in report.summaries:
        lines.append(
            f"| {s.mode} | {s.queries} | {s.passed} | {s.pass_rate:.1%} "
            f"| {s.mean_reciprocal_rank:.3f} | {s.seconds_per_query:.2f} |"
        )
    lines.append("")
    failures = report.failures()
    lines.append(f"## Failures ({len(failures)})")
    lines.append("")
    if failures:
        lines.append("| Query | Mode | Rank found | Text |")
        lines.append("|---|---|---|---|")
        for f in failures:
            found = str(f.rank) if f.rank is not None else f"not in top {report.depth}"
            lines.append(f"| {f.query_id} | {f.mode} | {found} | {_cell(text_by_id[f.query_id])} |")
    else:
        lines.append("None.")
    if report.unresolved:
        lines.append("")
        lines.append(f"## Unresolved queries ({len(report.unresolved)}, not counted)")
        lines.append("")
        for query_id, error in report.unresolved:
            lines.append(f"- {query_id}: {error}")
    return "\n".join(lines) + "\n"


def embed_throughput(conn: sqlite3.Connection, table: str) -> float | None:
    """Chunks per second over the embed runs that stored vectors in the table.

    Total chunks embedded over total run time, so short runs weigh less.
    None if no run has stored vectors there.
    """
    chunks = 0
    seconds = 0.0
    for row in conn.execute("SELECT parameters FROM processing_run WHERE stage = 'embed'"):
        parameters = json.loads(row["parameters"] or "{}")
        summary = parameters.get("summary") or {}
        if parameters.get("vector_table") == table and summary.get("chunks_embedded", 0) > 0:
            chunks += summary["chunks_embedded"]
            seconds += summary.get("duration_seconds", 0.0)
    return chunks / seconds if chunks and seconds > 0 else None


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def _modes(value: str) -> list[str]:
    modes = [mode.strip() for mode in value.split(",") if mode.strip()]
    unknown = [mode for mode in modes if mode not in MODES]
    if unknown or not modes:
        raise argparse.ArgumentTypeError(f"modes must be from {', '.join(MODES)}")
    return list(dict.fromkeys(modes))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check whether search ranks each query's known passage in the top results."
    )
    parser.add_argument("query_set", type=Path, help="query set TOML file (kept outside the repo)")
    parser.add_argument(
        "--config", type=Path, default=Path("config/config.toml"),
        help="configuration file (default: config/config.toml)",
    )
    parser.add_argument(
        "--modes", type=_modes, default=list(MODES),
        help=f"comma-separated modes to evaluate (default: {','.join(MODES)})",
    )
    parser.add_argument(
        "--top-k", type=_positive_int, default=DEFAULT_TOP_K,
        help=f"a query passes if its passage is in this many results (default: {DEFAULT_TOP_K})",
    )
    parser.add_argument(
        "--depth", type=_positive_int, default=DEFAULT_DEPTH,
        help=f"results inspected to report where a miss ranked (default: {DEFAULT_DEPTH})",
    )
    parser.add_argument(
        "--model",
        help="embedding model to evaluate (default: models.embedding); "
        "needs an [embedding_models] entry",
    )
    parser.add_argument(
        "--output", type=Path,
        help="folder for results.md and results.json (default: the query set's folder)",
    )
    args = parser.parse_args(argv)
    if args.depth < args.top_k:
        parser.error("--depth must be at least --top-k")

    configure_console()

    try:
        queries = load_query_set(args.query_set)
    except QuerySetError as exc:
        print(f"query set error: {exc}", file=sys.stderr)
        return EXIT_CONFIG_ERROR
    try:
        settings = load_settings(args.config)
        model = settings.embedding_model(args.model)
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return EXIT_CONFIG_ERROR
    if not settings.paths.database.is_file():
        print(f"database not found: {settings.paths.database}", file=sys.stderr)
        return EXIT_CONFIG_ERROR
    vector = VectorSettings(
        model=model.name, dimensions=model.dimensions, query_prefix=model.query_prefix
    )
    uses_vector = any(mode != MODE_KEYWORD for mode in args.modes)

    conn = connect(settings.paths.database)
    try:
        resolved = [resolve_query(conn, settings.paths.originals, q) for q in queries]
        throughput = embed_throughput(conn, vector_table_name(model.name, model.dimensions))
        with GatewayClient(settings.gateway) as client:
            report = evaluate(
                conn,
                resolved,
                args.modes,
                embedder=client if uses_vector else None,
                vector=vector if uses_vector else None,
                top_k=args.top_k,
                depth=args.depth,
            )
    except (SearchError, GatewayError) as exc:
        print(f"evaluation failed: {exc}", file=sys.stderr)
        if uses_vector:
            print("keyword search needs no gateway: try --modes keyword", file=sys.stderr)
        return EXIT_RUN_FAILED
    finally:
        conn.close()

    run: dict[str, object] = {
        "run at": datetime.now(UTC).isoformat(timespec="seconds"),
        "query set sha256": _sha256(args.query_set)[:12],
    }
    if uses_vector:
        run["embedding model"] = f"{vector.model} ({vector.dimensions})"
        run["query prefix"] = repr(model.query_prefix)
        run["document prefix"] = repr(model.document_prefix)
        if throughput is not None:
            run["embed throughput"] = f"{throughput:.2f} chunks/s"
    run["chunk size"] = f"{settings.chunk_max_chars}/{settings.chunk_overlap_chars} overlap"

    output = args.output or args.query_set.parent
    output.mkdir(parents=True, exist_ok=True)
    (output / "results.json").write_text(
        json.dumps(
            {
                "run": run,
                "top_k": report.top_k,
                "depth": report.depth,
                "summaries": [asdict(s) for s in report.summaries],
                "outcomes": [asdict(o) for o in report.outcomes],
                "unresolved": [{"id": i, "error": e} for i, e in report.unresolved],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    markdown = render_markdown(report, queries, run)
    (output / "results.md").write_text(markdown, encoding="utf-8")
    print(markdown)
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
