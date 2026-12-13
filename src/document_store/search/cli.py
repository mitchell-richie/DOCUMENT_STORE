"""Command-line search: python -m document_store.search "<query>"

Prints results to the console only. Nothing is logged or written to the
database: queries and snippets are case content.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

from document_store.config import ConfigError, load_settings
from document_store.db.connection import connect
from document_store.gateway import GatewayClient, GatewayError
from document_store.logs import configure_console
from document_store.search.service import (
    MODE_HYBRID,
    MODE_KEYWORD,
    MODES,
    SearchError,
    SearchFilters,
    SearchResult,
    Snippet,
    VectorSettings,
    search,
)

EXIT_OK = 0
EXIT_SEARCH_FAILED = 1
EXIT_CONFIG_ERROR = 2

HIGHLIGHT_OPEN = "«"
HIGHLIGHT_CLOSE = "»"


def _positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def render_snippet(snippet: Snippet) -> str:
    """Snippet text with highlighted spans wrapped in guillemets."""
    parts = []
    position = 0
    for start, end in snippet.highlights:
        parts.append(snippet.text[position:start])
        parts.append(HIGHLIGHT_OPEN + snippet.text[start:end] + HIGHLIGHT_CLOSE)
        position = end
    parts.append(snippet.text[position:])
    return " ".join("".join(parts).split())


def _pages(result: SearchResult) -> str:
    if result.page_start is None:
        return "-"
    if result.page_end is None or result.page_end == result.page_start:
        return str(result.page_start)
    return f"{result.page_start}-{result.page_end}"


def _ranks(result: SearchResult) -> str:
    keyword = result.keyword_rank if result.keyword_rank is not None else "-"
    vector = result.vector_rank if result.vector_rank is not None else "-"
    return f"keyword {keyword}, vector {vector}"


def _print_text(results: list[SearchResult]) -> None:
    if not results:
        print("no results")
        return
    for number, result in enumerate(results, start=1):
        title = result.document_title or f"document {result.document_id}"
        dated = (
            f", dated {result.doc_date} ({result.doc_date_source})" if result.doc_date else ""
        )
        print(
            f"{number}. {title} (document {result.document_id}, {result.doc_class}{dated}), "
            f"page {_pages(result)}"
        )
        line = (
            f"   chunk {result.chunk_id}, chars {result.char_start}-{result.char_end}, "
            f"score {result.score:.4f} ({_ranks(result)})"
        )
        if result.ocr_confidence is not None:
            line += f", OCR confidence {result.ocr_confidence:.2f}"
        print(line)
        print(f"   {render_snippet(result.snippet)}")
        print()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Search stored chunks by keyword (FTS5), meaning (vectors), or both."
    )
    parser.add_argument("query", help="search text; double quotes mark an exact phrase")
    parser.add_argument(
        "--config",
        type=Path,
        default=Path("config/config.toml"),
        help="configuration file (default: config/config.toml)",
    )
    parser.add_argument(
        "--mode",
        choices=MODES,
        default=MODE_HYBRID,
        help="hybrid merges keyword and vector results by reciprocal rank fusion "
        "(default: hybrid)",
    )
    parser.add_argument(
        "--limit", type=_positive_int, default=10, help="results to show (default: 10)"
    )
    parser.add_argument(
        "--candidates",
        type=_positive_int,
        default=50,
        help="chunks taken from each of keyword and vector search before merging (default: 50)",
    )
    parser.add_argument("--json", action="store_true", help="print results as JSON")
    filters = parser.add_argument_group(
        "filters", "applied before ranking; all given filters must pass"
    )
    filters.add_argument(
        "--from", dest="date_from", metavar="YYYY-MM-DD", help="documents dated on or after"
    )
    filters.add_argument(
        "--to", dest="date_to", metavar="YYYY-MM-DD", help="documents dated on or before"
    )
    filters.add_argument(
        "--include-undated",
        action="store_true",
        help="with --from or --to, also keep documents that have no date",
    )
    filters.add_argument(
        "--class",
        dest="doc_classes",
        action="append",
        default=[],
        metavar="DOC_CLASS",
        help="documents of this class; repeat to allow several",
    )
    filters.add_argument(
        "--entity",
        dest="entity_ids",
        action="append",
        type=_positive_int,
        default=[],
        metavar="ENTITY_ID",
        help="documents mentioning this entity (not rejected); repeat to require several",
    )
    filters.add_argument(
        "--min-ocr-confidence",
        type=float,
        metavar="0-1",
        help="chunks with at least this OCR confidence; chunks without OCR text always pass",
    )
    args = parser.parse_args(argv)
    if args.include_undated and args.date_from is None and args.date_to is None:
        parser.error("--include-undated needs --from or --to")
    try:
        search_filters = SearchFilters(
            date_from=args.date_from,
            date_to=args.date_to,
            include_undated=args.include_undated,
            doc_classes=frozenset(args.doc_classes),
            entity_ids=frozenset(args.entity_ids),
            min_ocr_confidence=args.min_ocr_confidence,
        )
    except ValueError as exc:
        parser.error(str(exc))

    configure_console()

    try:
        settings = load_settings(args.config)
        model = settings.embedding_model()
        vector = VectorSettings(
            model=model.name, dimensions=model.dimensions, query_prefix=model.query_prefix
        )
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return EXIT_CONFIG_ERROR
    if not settings.paths.database.is_file():
        print(f"database not found: {settings.paths.database}", file=sys.stderr)
        return EXIT_CONFIG_ERROR

    conn = connect(settings.paths.database)
    try:
        with GatewayClient(settings.gateway) as client:
            results = search(
                conn,
                args.query,
                mode=args.mode,
                limit=args.limit,
                candidates=args.candidates,
                embedder=None if args.mode == MODE_KEYWORD else client,
                vector=None if args.mode == MODE_KEYWORD else vector,
                filters=search_filters,
            )
    except (SearchError, GatewayError) as exc:
        print(f"search failed: {exc}", file=sys.stderr)
        if args.mode != MODE_KEYWORD:
            print("keyword search needs no gateway: try --mode keyword", file=sys.stderr)
        return EXIT_SEARCH_FAILED
    finally:
        conn.close()

    if args.json:
        print(json.dumps([asdict(result) for result in results], ensure_ascii=False, indent=2))
    else:
        _print_text(results)
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
