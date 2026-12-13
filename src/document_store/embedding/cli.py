"""Command-line embedding run: python -m document_store.embedding"""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import UTC, datetime
from pathlib import Path

from document_store.config import ConfigError, load_settings
from document_store.db.connection import connect
from document_store.db.migrate import migrate
from document_store.db.vector import vector_table_name
from document_store.embedding.pipeline import (
    CONFIG_STOPS,
    STOPPED_CRASHED,
    EmbedSettings,
    EmbedSummary,
    embed_chunks,
)
from document_store.gateway import GatewayClient
from document_store.ingest.runlog import finish_run, start_run
from document_store.logs import configure_console, run_log_file

log = logging.getLogger(__name__)

EXIT_OK = 0
EXIT_INCOMPLETE = 1
EXIT_CONFIG_ERROR = 2
EXIT_UNEXPECTED = 3


def _positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Embed stored chunks for vector search, through the LLM Gateway."
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=Path("config/config.toml"),
        help="configuration file (default: config/config.toml)",
    )
    parser.add_argument(
        "--limit",
        type=_positive_int,
        default=None,
        help="embed at most this many pending chunks (default: all)",
    )
    parser.add_argument(
        "--model",
        help="embedding model to use instead of models.embedding; needs an "
        "[embedding_models] entry (for comparing models, STORY-4.6)",
    )
    args = parser.parse_args(argv)

    configure_console()

    try:
        settings = load_settings(args.config)
        model = settings.embedding_model(args.model)
        embed_settings = EmbedSettings(
            model=model.name,
            dimensions=model.dimensions,
            batch_size=settings.gateway.embed_batch_size,
            limit=args.limit,
            document_prefix=model.document_prefix,
        )
        if embed_settings.dimensions < 1:
            raise ConfigError("models.embedding_dimensions must be positive")
        table = vector_table_name(embed_settings.model, embed_settings.dimensions)
    except (ConfigError, ValueError) as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return EXIT_CONFIG_ERROR

    summary = EmbedSummary()
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    with (
        run_log_file(settings.paths.logs, "embed", stamp) as log_path,
        GatewayClient(settings.gateway) as client,
    ):
        conn = connect(settings.paths.database)
        try:
            migrate(conn)
            run_id = start_run(
                conn,
                stage="embed",
                model_id=embed_settings.model,
                parameters={
                    "dimensions": embed_settings.dimensions,
                    "batch_size": embed_settings.batch_size,
                    "vector_table": table,
                    "limit": embed_settings.limit,
                    "document_prefix": model.document_prefix,
                    "query_prefix": model.query_prefix,
                    "log_file": str(log_path),
                },
            )
            try:
                embed_chunks(conn, client, embed_settings, summary)
            except Exception:
                log.exception("embedding run %s crashed", run_id)
                summary.stopped = STOPPED_CRASHED
                summary.stop_message = "unexpected error; see log file"
            # A stopped or crashed run is still finished: finished_at records
            # when it ended, and the summary says how far it got and why.
            finish_run(conn, run_id, summary.to_dict())
        finally:
            conn.close()

    print(f"model:             {embed_settings.model} ({table})")
    print(f"chunks pending:    {summary.chunks_pending}")
    print(f"chunks embedded:   {summary.chunks_embedded}")
    print(f"duration:          {summary.duration_seconds:.1f}s")
    if summary.chunks_embedded and summary.duration_seconds > 0:
        rate = summary.chunks_embedded / summary.duration_seconds
        print(f"throughput:        {rate:.2f} chunks/s")
    print(f"log file:          {log_path}")

    if summary.stopped is None:
        return EXIT_OK
    print(f"embedding stopped ({summary.stopped}): {summary.stop_message}", file=sys.stderr)
    if summary.stopped == STOPPED_CRASHED:
        return EXIT_UNEXPECTED
    if summary.stopped in CONFIG_STOPS:
        return EXIT_CONFIG_ERROR
    print("chunks embedded so far are kept; run again to continue", file=sys.stderr)
    return EXIT_INCOMPLETE


if __name__ == "__main__":
    sys.exit(main())
