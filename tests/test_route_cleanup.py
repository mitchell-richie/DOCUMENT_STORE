"""Tests for removing derived data when a document leaves a content route (STORY-4.11)."""

import shutil
import sqlite3
from pathlib import Path

import pytest

from conftest import FakeEmbedder, NoEngine
from document_store.chunking.pipeline import ChunkSettings, chunk_documents
from document_store.db.vector import vector_table_name
from document_store.embedding.pipeline import EmbedSettings, EmbedSummary, embed_chunks
from document_store.extract.ocr import OcrCache
from document_store.ingest.documents import RiskAcknowledgementRequired, change_route
from document_store.ingest.pipeline import ingest_folder
from document_store.ingest.review import reclassify
from document_store.search.service import MODE_KEYWORD, search

MODEL = "bge-m3"
DIMENSIONS = 4
TABLE = vector_table_name(MODEL, DIMENSIONS)
SETTINGS = ChunkSettings(max_chars=2000, overlap_chars=200, ocr_threshold=0.6)


def _chunk_and_embed(conn: sqlite3.Connection, cache: OcrCache) -> None:
    chunk_documents(conn, NoEngine(), cache, SETTINGS)
    embed_chunks(
        conn, FakeEmbedder(DIMENSIONS), EmbedSettings(MODEL, DIMENSIONS, batch_size=8),
        EmbedSummary(),
    )


@pytest.fixture
def cache(tmp_path: Path) -> OcrCache:
    return OcrCache(tmp_path / "cache")


@pytest.fixture
def indexed(conn, classifier, router, originals: Path, cache: OcrCache) -> sqlite3.Connection:
    """The letter (correspondence, standard) and the order (in_camera, local_only),
    ingested, chunked, and embedded."""
    ingest_folder(conn, classifier, router, originals, originals)
    _chunk_and_embed(conn, cache)
    return conn


def _document(conn: sqlite3.Connection, title: str) -> int:
    return conn.execute("SELECT id FROM document WHERE title = ?", (title,)).fetchone()["id"]


def _chunk_ids(conn: sqlite3.Connection, document_id: int) -> list[int]:
    rows = conn.execute(
        "SELECT id FROM chunk WHERE document_id = ? ORDER BY id", (document_id,)
    ).fetchall()
    return [row["id"] for row in rows]


def _vector_ids(conn: sqlite3.Connection) -> list[int]:
    return [row["chunk_id"] for row in conn.execute(f"SELECT chunk_id FROM {TABLE} ORDER BY 1")]


def _fts_matches(conn: sqlite3.Connection, term: str) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM chunk_fts WHERE chunk_fts MATCH ?", (term,)
    ).fetchone()[0]


def _assert_no_derived_data(conn: sqlite3.Connection, document_id: int, removed: list[int]) -> None:
    assert _chunk_ids(conn, document_id) == []
    assert not set(removed) & set(_vector_ids(conn))
    # "numbered" occurs only in the letter's text.
    assert _fts_matches(conn, "numbered") == 0
    assert search(conn, "numbered paragraph", mode=MODE_KEYWORD) == []


def test_reclassification_to_financial_statement_removes_chunks_fts_and_vectors(
    indexed: sqlite3.Connection, router
) -> None:
    letter = _document(indexed, "letter.docx")
    order = _document(indexed, "order.pdf")
    letter_chunks = _chunk_ids(indexed, letter)
    order_chunks = _chunk_ids(indexed, order)
    assert letter_chunks and set(letter_chunks) <= set(_vector_ids(indexed))
    assert _fts_matches(indexed, "numbered") > 0

    reclassify(indexed, router, letter, "financial_statement", "bank statement, misfiled")

    route = indexed.execute(
        "SELECT processing_route FROM document WHERE id = ?", (letter,)
    ).fetchone()[0]
    assert route == "external"
    _assert_no_derived_data(indexed, letter, letter_chunks)
    # Other documents are untouched.
    assert _chunk_ids(indexed, order) == order_chunks
    assert set(order_chunks) <= set(_vector_ids(indexed))


def test_reclassification_between_content_routes_keeps_chunks_and_vectors(
    indexed: sqlite3.Connection, router
) -> None:
    letter = _document(indexed, "letter.docx")
    chunks = _chunk_ids(indexed, letter)
    vectors = _vector_ids(indexed)

    reclassify(indexed, router, letter, "court_filing", "a filed letter")  # standard -> standard
    reclassify(indexed, router, letter, "in_camera", "sealed")  # standard -> local_only

    assert _chunk_ids(indexed, letter) == chunks
    assert _vector_ids(indexed) == vectors


def test_manual_route_change_to_index_only_removes_derived_data(
    indexed: sqlite3.Connection,
) -> None:
    letter = _document(indexed, "letter.docx")
    chunks = _chunk_ids(indexed, letter)

    change_route(indexed, letter, "index_only", "keep out of search")

    _assert_no_derived_data(indexed, letter, chunks)


def test_automatic_upgrade_at_ingestion_removes_derived_data(
    indexed: sqlite3.Connection, classifier, router, originals: Path
) -> None:
    letter = _document(indexed, "letter.docx")
    chunks = _chunk_ids(indexed, letter)
    (originals / "statements").mkdir()
    shutil.copy(
        originals / "correspondence" / "letter.docx",
        originals / "statements" / "bank_statement_copy.docx",
    )

    ingest_folder(indexed, classifier, router, originals, originals)

    route = indexed.execute(
        "SELECT processing_route FROM document WHERE id = ?", (letter,)
    ).fetchone()[0]
    assert route == "external"
    _assert_no_derived_data(indexed, letter, chunks)


def test_failed_route_change_keeps_everything(indexed: sqlite3.Connection) -> None:
    letter = _document(indexed, "letter.docx")
    chunks = _chunk_ids(indexed, letter)
    vectors = _vector_ids(indexed)
    # The audit row is written after the chunks are deleted; failing it must
    # roll back the deletion, vectors included.
    indexed.execute(
        "CREATE TEMP TRIGGER fail_audit BEFORE INSERT ON document_route_change "
        "BEGIN SELECT RAISE(ABORT, 'audit failed'); END"
    )

    with pytest.raises(sqlite3.IntegrityError, match="audit failed"):
        change_route(indexed, letter, "index_only", "keep out of search")

    route = indexed.execute(
        "SELECT processing_route FROM document WHERE id = ?", (letter,)
    ).fetchone()[0]
    assert route == "standard"
    assert _chunk_ids(indexed, letter) == chunks
    assert _vector_ids(indexed) == vectors
    assert _fts_matches(indexed, "numbered") > 0


def test_refused_downgrade_keeps_everything(indexed: sqlite3.Connection) -> None:
    order = _document(indexed, "order.pdf")  # local_only
    chunks = _chunk_ids(indexed, order)

    with pytest.raises(RiskAcknowledgementRequired):
        change_route(indexed, order, "index_only", "no acknowledgement")

    assert _chunk_ids(indexed, order) == chunks


def test_extraction_rows_citing_removed_chunks_are_removed(
    indexed: sqlite3.Connection,
) -> None:
    letter = _document(indexed, "letter.docx")
    chunk = _chunk_ids(indexed, letter)[0]
    indexed.execute(
        "INSERT INTO entity (id, entity_type, canonical_name, created_at) "
        "VALUES (1, 'person', 'A. Person', '2025-01-01T00:00:00+00:00')"
    )
    indexed.execute(
        "INSERT INTO entity_mention (entity_id, chunk_id, quote, created_at) "
        "VALUES (1, ?, 'quoted text', '2025-01-01T00:00:00+00:00')",
        (chunk,),
    )
    indexed.commit()

    change_route(indexed, letter, "external", "held by the bank statement tool")

    assert indexed.execute("SELECT COUNT(*) FROM entity_mention").fetchone()[0] == 0
    # The entity itself is not document content and stays.
    assert indexed.execute("SELECT COUNT(*) FROM entity").fetchone()[0] == 1


def test_returning_to_a_content_route_rebuilds_on_the_next_runs(
    indexed: sqlite3.Connection, cache: OcrCache
) -> None:
    letter = _document(indexed, "letter.docx")
    change_route(indexed, letter, "index_only", "keep out of search")
    change_route(indexed, letter, "standard", "back in", risk_acknowledged=True)
    assert _chunk_ids(indexed, letter) == []

    _chunk_and_embed(indexed, cache)

    chunks = _chunk_ids(indexed, letter)
    assert chunks and set(chunks) <= set(_vector_ids(indexed))
    assert _fts_matches(indexed, "numbered") > 0
