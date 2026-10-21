"""Command-line chunking run: python -m document_store.chunking"""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import UTC, datetime
from pathlib import Path

from document_store.chunking.chunker import CHUNK_METHOD
from document_store.chunking.pipeline import ChunkSettings, chunk_documents
from document_store.config import ConfigError, load_settings
from document_store.db.connection import connect
from document_store.db.migrate import migrate
from document_store.extract.ocr import OcrCache
from document_store.ingest.runlog import finish_run, start_run
from document_store.logs import configure_console, run_log_file
from document_store.ocr.lazy import LazyEngine
from document_store.ocr.paddle import create_engine

log = logging.getLogger(__name__)

EXIT_OK = 0
EXIT_FILE_ERRORS = 1
EXIT_CONFIG_ERROR = 2
EXIT_UNEXPECTED = 3


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Chunk registered documents for search and embedding."
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=Path("config/config.toml"),
        help="configuration file (default: config/config.toml)",
    )
    args = parser.parse_args(argv)

    configure_console()

    try:
        settings = load_settings(args.config)
        chunk_settings = ChunkSettings(
            max_chars=settings.chunk_max_chars,
            overlap_chars=settings.chunk_overlap_chars,
            ocr_threshold=settings.ocr_confidence_threshold,
            min_text_chars=settings.ocr_min_text_chars,
        )
        if chunk_settings.max_chars < 1:
            raise ConfigError("chunking.max_chars must be positive")
        if not 0 <= chunk_settings.overlap_chars < chunk_settings.max_chars:
            raise ConfigError("chunking.overlap_chars must be between 0 and max_chars - 1")
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return EXIT_CONFIG_ERROR

    cache = OcrCache(settings.paths.cache, dpi=settings.ocr_dpi)
    engine = LazyEngine(lambda: create_engine())

    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    with run_log_file(settings.paths.logs, "chunk", stamp) as log_path:
        conn = connect(settings.paths.database)
        try:
            migrate(conn)
            run_id = start_run(
                conn,
                stage="chunk",
                model_id=CHUNK_METHOD,
                parameters={
                    "max_chars": chunk_settings.max_chars,
                    "overlap_chars": chunk_settings.overlap_chars,
                    "ocr_engine_tag": cache.engine_tag,
                    "log_file": str(log_path),
                },
            )
            try:
                summary = chunk_documents(conn, engine, cache, chunk_settings)
            except Exception:
                # finished_at stays NULL, marking the run as incomplete.
                log.exception("chunking run %s crashed", run_id)
                print("chunking crashed; see log file", file=sys.stderr)
                return EXIT_UNEXPECTED
            finish_run(conn, run_id, summary.to_dict())
        finally:
            conn.close()

    print(f"documents chunked: {summary.documents_processed}")
    print(f"documents changed: {summary.documents_changed}")
    print(f"chunks stored:     {summary.chunks_stored}")
    print(f"documents failed:  {len(summary.errors)}")
    print(f"log file:          {log_path}")
    for title, message in summary.errors:
        print(f"  failed: {title}: {message}", file=sys.stderr)

    return EXIT_FILE_ERRORS if summary.errors else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
