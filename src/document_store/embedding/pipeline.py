"""Embedding run over stored chunks (STORY-4.5).

Embeds every chunk on a content route (local_only or standard) that has no
vector yet in the active model's table, through the LLM Gateway. Each batch
is committed on its own, so an interrupted run keeps its progress and the
next run resumes from the first chunk still lacking a vector.

The route is checked here as well as at chunking, as a safeguard: a document
that leaves a content route has its chunks deleted in the same transaction
(STORY-4.11), so none should be found.

Models that expect a task prefix get the configured document prefix before
each chunk's text (STORY-4.6). Vectors made with different prefixes are not
comparable, so a run whose prefix differs from the one the table's existing
vectors were made with stops before embedding anything.

Privacy: chunk text is sent only to the gateway and never logged.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from document_store.constants import CONTENT_ROUTES
from document_store.db.vector import ensure_vector_table, insert_embeddings
from document_store.gateway import (
    EmbedResult,
    GatewayAuthError,
    GatewayError,
    GatewayRequestError,
    GatewayUnavailableError,
)

log = logging.getLogger(__name__)

# Values of EmbedSummary.stopped.
STOPPED_AUTH = "auth_error"
STOPPED_REQUEST = "request_error"
STOPPED_DIMENSIONS = "dimension_mismatch"
STOPPED_UNAVAILABLE = "gateway_unavailable"
STOPPED_GATEWAY = "gateway_error"
STOPPED_PREFIX = "prefix_mismatch"
STOPPED_CRASHED = "crashed"

# Stops caused by configuration: every later batch would fail the same way.
CONFIG_STOPS = frozenset({STOPPED_AUTH, STOPPED_REQUEST, STOPPED_DIMENSIONS, STOPPED_PREFIX})


class Embedder(Protocol):
    def embed(self, texts: Sequence[str], model: str) -> EmbedResult: ...


@dataclass(frozen=True)
class EmbedSettings:
    model: str
    dimensions: int
    batch_size: int
    limit: int | None = None
    document_prefix: str = ""


@dataclass
class EmbedSummary:
    chunks_pending: int = 0
    chunks_embedded: int = 0
    batches: int = 0
    duration_seconds: float = 0.0
    stopped: str | None = None
    stop_message: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Counts, timing, and the stop reason, for the run log. No chunk content."""
        return {
            "chunks_pending": self.chunks_pending,
            "chunks_embedded": self.chunks_embedded,
            "batches": self.batches,
            "duration_seconds": round(self.duration_seconds, 3),
            "stopped": self.stopped,
            "stop_message": self.stop_message,
        }


def _placeholders(count: int) -> str:
    return ", ".join("?" for _ in range(count))


def pending_chunk_ids(conn: sqlite3.Connection, table: str) -> list[int]:
    """IDs of chunks on a content route with no vector in the table, in ID order."""
    routes = sorted(CONTENT_ROUTES)
    rows = conn.execute(
        "SELECT c.id FROM chunk c JOIN document d ON d.id = c.document_id "
        f"WHERE d.processing_route IN ({_placeholders(len(routes))}) "
        f"AND c.id NOT IN (SELECT chunk_id FROM {table}) "
        "ORDER BY c.id",
        routes,
    ).fetchall()
    return [row["id"] for row in rows]


def stored_prefix(conn: sqlite3.Connection, table: str) -> str | None:
    """The document prefix the table's vectors were made with, or None if it has none.

    Taken from the latest embed run for the table that stored vectors. Runs
    from before prefixes were recorded used none.
    """
    if conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() is None:
        return None
    rows = conn.execute(
        "SELECT parameters FROM processing_run WHERE stage = 'embed' ORDER BY id DESC"
    ).fetchall()
    for row in rows:
        parameters = json.loads(row["parameters"] or "{}")
        if parameters.get("vector_table") != table:
            continue
        if (parameters.get("summary") or {}).get("chunks_embedded", 0) > 0:
            return parameters.get("document_prefix", "")
    return ""


def _chunk_texts(conn: sqlite3.Connection, ids: Sequence[int]) -> list[tuple[int, str]]:
    """(id, text) for those of the given chunks that still exist, in ID order."""
    rows = conn.execute(
        f"SELECT id, text FROM chunk WHERE id IN ({_placeholders(len(ids))}) ORDER BY id",
        list(ids),
    ).fetchall()
    return [(row["id"], row["text"]) for row in rows]


def _store_batch(
    conn: sqlite3.Connection, table: str, ids: Sequence[int], vectors: Sequence[Sequence[float]]
) -> int:
    """Insert vectors for chunks still present, in one transaction. Returns the count.

    A chunk re-chunked away while its batch was at the gateway is skipped,
    so no vector is left without a chunk.
    """
    with conn:
        live = {
            row["id"]
            for row in conn.execute(
                f"SELECT id FROM chunk WHERE id IN ({_placeholders(len(ids))})", list(ids)
            )
        }
        items = [(chunk_id, vec) for chunk_id, vec in zip(ids, vectors, strict=True) if chunk_id in live]
        insert_embeddings(conn, table, items)
    return len(items)


def _stop(summary: EmbedSummary, reason: str, message: str) -> None:
    summary.stopped = reason
    summary.stop_message = message
    log.error("embedding stopped (%s): %s", reason, message)


def embed_chunks(
    conn: sqlite3.Connection,
    client: Embedder,
    settings: EmbedSettings,
    summary: EmbedSummary,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Embed pending chunks in batches, updating summary as each batch is stored.

    Gateway failures and a dimension mismatch stop the run and are recorded
    in summary.stopped. Batches stored before the stop are kept. Any other
    exception propagates; summary still holds the progress made.
    """
    started = clock()
    try:
        with conn:
            table = ensure_vector_table(conn, settings.model, settings.dimensions)
        previous = stored_prefix(conn, table)
        if previous is not None and previous != settings.document_prefix:
            _stop(
                summary,
                STOPPED_PREFIX,
                f"{table} holds vectors made with document prefix {previous!r}, "
                f"not the configured {settings.document_prefix!r}; drop the table "
                "and re-embed, or restore the previous prefix",
            )
            return
        ids = pending_chunk_ids(conn, table)
        summary.chunks_pending = len(ids)
        if settings.limit is not None:
            ids = ids[: settings.limit]
        log.info(
            "%d chunk(s) pending for %s; embedding %d", summary.chunks_pending, table, len(ids)
        )

        total_batches = -(-len(ids) // settings.batch_size)
        for start in range(0, len(ids), settings.batch_size):
            chunks = _chunk_texts(conn, ids[start : start + settings.batch_size])
            if not chunks:
                continue
            batch_ids = [chunk_id for chunk_id, _ in chunks]
            try:
                result = client.embed(
                    [settings.document_prefix + text for _, text in chunks], settings.model
                )
            except GatewayAuthError as exc:
                _stop(summary, STOPPED_AUTH, str(exc))
                return
            except GatewayRequestError as exc:
                _stop(summary, STOPPED_REQUEST, str(exc))
                return
            except GatewayUnavailableError as exc:
                _stop(summary, STOPPED_UNAVAILABLE, str(exc))
                return
            except GatewayError as exc:
                _stop(summary, STOPPED_GATEWAY, str(exc))
                return

            if result.dimensions != settings.dimensions:
                _stop(
                    summary,
                    STOPPED_DIMENSIONS,
                    f"model {settings.model} returned {result.dimensions} dimensions; "
                    f"models.embedding_dimensions is {settings.dimensions}",
                )
                return

            summary.chunks_embedded += _store_batch(conn, table, batch_ids, result.embeddings)
            summary.batches += 1
            log.info(
                "batch %d of %d: %d chunk(s) embedded so far",
                summary.batches, total_batches, summary.chunks_embedded,
            )
    finally:
        summary.duration_seconds = clock() - started
