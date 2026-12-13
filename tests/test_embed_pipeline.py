"""Tests for the embedding run (STORY-4.5)."""

import shutil
import sqlite3
from pathlib import Path

import pytest

from conftest import FakeEmbedder, NoEngine, insert_chunk
from document_store.chunking.pipeline import ChunkSettings, chunk_documents
from document_store.db.vector import vector_table_name
from document_store.embedding.pipeline import (
    STOPPED_AUTH,
    STOPPED_DIMENSIONS,
    STOPPED_REQUEST,
    STOPPED_UNAVAILABLE,
    EmbedSettings,
    EmbedSummary,
    embed_chunks,
)
from document_store.extract.ocr import OcrCache
from document_store.gateway import (
    GatewayAuthError,
    GatewayRequestError,
    GatewayUnavailableError,
)
from document_store.ingest.pipeline import ingest_folder

MODEL = "bge-m3"
DIMENSIONS = 4
TABLE = vector_table_name(MODEL, DIMENSIONS)


def _settings(batch_size: int = 2, limit: int | None = None) -> EmbedSettings:
    return EmbedSettings(model=MODEL, dimensions=DIMENSIONS, batch_size=batch_size, limit=limit)


def _run(
    conn: sqlite3.Connection, client: FakeEmbedder, **settings: int | None
) -> EmbedSummary:
    summary = EmbedSummary()
    embed_chunks(conn, client, _settings(**settings), summary)
    return summary


def _embedded_ids(conn: sqlite3.Connection) -> list[int]:
    return [row["chunk_id"] for row in conn.execute(f"SELECT chunk_id FROM {TABLE} ORDER BY chunk_id")]


def _chunks(conn: sqlite3.Connection, count: int) -> list[int]:
    ids = [insert_chunk(conn, f"chunk text {n}", ordinal=n) for n in range(count)]
    conn.commit()
    return ids


def test_every_chunk_of_fixture_documents_is_embedded(
    conn, classifier, router, originals: Path, fixtures_dir: Path, tmp_path: Path
) -> None:
    (originals / "statements").mkdir()
    shutil.copy(
        fixtures_dir / "bank_statement_synthetic_2024-01.pdf",
        originals / "statements" / "bank_statement_synthetic_2024-01.pdf",
    )
    ingest_folder(conn, classifier, router, originals, originals)
    chunk_documents(
        conn, NoEngine(), OcrCache(tmp_path / "cache"),
        ChunkSettings(max_chars=2000, overlap_chars=200, ocr_threshold=0.6),
    )
    chunk_ids = [row["id"] for row in conn.execute("SELECT id FROM chunk ORDER BY id")]
    assert chunk_ids, "fixture documents should produce chunks"

    client = FakeEmbedder(DIMENSIONS)
    summary = _run(conn, client)

    assert summary.stopped is None
    assert summary.chunks_pending == summary.chunks_embedded == len(chunk_ids)
    assert _embedded_ids(conn) == chunk_ids
    # The bank statement has no chunks, so nothing of it reaches the gateway.
    assert conn.execute(
        f"SELECT COUNT(*) FROM {TABLE} v JOIN chunk c ON c.id = v.chunk_id "
        "JOIN document d ON d.id = c.document_id WHERE d.processing_route = 'external'"
    ).fetchone()[0] == 0


def test_batches_follow_batch_size(conn) -> None:
    _chunks(conn, 5)
    client = FakeEmbedder(DIMENSIONS)

    summary = _run(conn, client, batch_size=2)

    assert [len(call) for call in client.calls] == [2, 2, 1]
    assert summary.batches == 3
    assert summary.chunks_embedded == 5


def test_rerun_creates_no_duplicates_and_calls_no_gateway(conn) -> None:
    ids = _chunks(conn, 3)
    _run(conn, FakeEmbedder(DIMENSIONS))

    client = FakeEmbedder(DIMENSIONS)
    summary = _run(conn, client)

    assert client.calls == []
    assert summary.chunks_pending == summary.chunks_embedded == 0
    assert _embedded_ids(conn) == ids


def test_new_chunks_are_embedded_on_rerun(conn) -> None:
    first = _chunks(conn, 2)
    _run(conn, FakeEmbedder(DIMENSIONS))
    later = insert_chunk(conn, "added later", ordinal=10)
    conn.commit()

    client = FakeEmbedder(DIMENSIONS)
    summary = _run(conn, client)

    assert client.calls == [["added later"]]
    assert summary.chunks_embedded == 1
    assert _embedded_ids(conn) == [*first, later]


def test_limit_embeds_first_pending_chunks_only(conn) -> None:
    ids = _chunks(conn, 5)

    summary = _run(conn, FakeEmbedder(DIMENSIONS), limit=3)

    assert summary.chunks_pending == 5
    assert summary.chunks_embedded == 3
    assert _embedded_ids(conn) == ids[:3]


def test_chunks_of_document_moved_off_content_route_are_skipped(conn) -> None:
    _chunks(conn, 2)
    conn.execute("UPDATE document SET processing_route = 'external' WHERE id = 1")
    conn.commit()
    client = FakeEmbedder(DIMENSIONS)

    summary = _run(conn, client)

    assert client.calls == []
    assert summary.chunks_pending == 0
    assert _embedded_ids(conn) == []


def test_dimension_mismatch_stops_before_any_write(conn) -> None:
    _chunks(conn, 3)

    summary = _run(conn, FakeEmbedder(dimensions=8))

    assert summary.stopped == STOPPED_DIMENSIONS
    assert "8 dimensions" in (summary.stop_message or "")
    assert summary.chunks_embedded == 0
    assert _embedded_ids(conn) == []


def test_gateway_outage_keeps_stored_batches_and_rerun_resumes(conn) -> None:
    ids = _chunks(conn, 5)
    outage = GatewayUnavailableError("gateway /embed unavailable after 3 attempt(s): status 503")

    summary = _run(conn, FakeEmbedder(DIMENSIONS, fail_on={2: outage}), batch_size=2)

    assert summary.stopped == STOPPED_UNAVAILABLE
    assert summary.chunks_embedded == 2
    assert summary.batches == 1
    assert _embedded_ids(conn) == ids[:2]

    client = FakeEmbedder(DIMENSIONS)
    resumed = _run(conn, client, batch_size=2)

    assert resumed.stopped is None
    assert resumed.chunks_pending == resumed.chunks_embedded == 3
    assert client.calls == [["chunk text 2", "chunk text 3"], ["chunk text 4"]]
    assert _embedded_ids(conn) == ids


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (GatewayAuthError("gateway rejected the API key (401)"), STOPPED_AUTH),
        (GatewayRequestError("gateway rejected the request to /embed (400)"), STOPPED_REQUEST),
    ],
)
def test_configuration_failures_stop_the_run(conn, error: Exception, reason: str) -> None:
    _chunks(conn, 3)
    client = FakeEmbedder(DIMENSIONS, fail_on={1: error})

    summary = _run(conn, client, batch_size=1)

    assert summary.stopped == reason
    assert len(client.calls) == 1  # no further batches are attempted
    assert _embedded_ids(conn) == []


def test_chunk_removed_while_its_batch_is_at_the_gateway_gets_no_vector(conn) -> None:
    ids = _chunks(conn, 2)

    def rechunk(_call: int) -> None:
        conn.execute("DELETE FROM chunk WHERE id = ?", (ids[0],))
        conn.commit()

    summary = _run(conn, FakeEmbedder(DIMENSIONS, before_reply=rechunk))

    assert summary.chunks_embedded == 1
    assert _embedded_ids(conn) == [ids[1]]


def test_unexpected_error_propagates_with_progress_recorded(conn) -> None:
    _chunks(conn, 4)
    client = FakeEmbedder(DIMENSIONS, fail_on={2: RuntimeError("boom")})
    summary = EmbedSummary()

    with pytest.raises(RuntimeError):
        embed_chunks(conn, client, _settings(batch_size=2), summary)

    assert summary.chunks_embedded == 2
    assert summary.duration_seconds >= 0
