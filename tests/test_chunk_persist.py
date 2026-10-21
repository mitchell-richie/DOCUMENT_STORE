"""Tests for chunk persistence (STORY-4.3)."""

import sqlite3
from pathlib import Path

import pytest

from document_store.chunking.chunker import CHUNK_METHOD, Chunk, chunk_document
from document_store.chunking.persist import load_chunks, replace_chunks
from document_store.chunking.structure import detect_structure
from document_store.chunking.text import from_pdf
from document_store.db.vector import ensure_vector_table, insert_embeddings, nearest
from document_store.extract.pdf import extract_pdf
from document_store.ingest.documents import create_or_update_document
from document_store.ingest.register import register_file


@pytest.fixture
def document(conn: sqlite3.Connection, fixtures_dir: Path) -> tuple[int, Path]:
    path = fixtures_dir / "native.pdf"
    source = register_file(conn, path).source_file_id
    document_id = create_or_update_document(
        conn, source, "correspondence", "standard", "native.pdf"
    ).document_id
    return document_id, path


def _chunks(path: Path, max_chars: int) -> tuple[Chunk, ...]:
    doc = from_pdf(extract_pdf(path))
    return chunk_document(doc, detect_structure(doc), max_chars, 0)


def test_stored_text_matches_offsets_and_ordinals_are_contiguous(
    conn: sqlite3.Connection, document: tuple[int, Path]
) -> None:
    document_id, path = document
    update = replace_chunks(conn, document_id, _chunks(path, 40), CHUNK_METHOD)
    assert update.replaced and update.stored > 1

    canonical = from_pdf(extract_pdf(path)).text
    stored = load_chunks(conn, document_id)
    assert [c.ordinal for c in stored] == list(range(len(stored)))
    for chunk in stored:
        assert canonical[chunk.char_start : chunk.char_end] == chunk.text
        assert chunk.chunk_method == CHUNK_METHOD
        assert chunk.page_start is not None


def test_rechunking_unchanged_document_keeps_chunk_ids(
    conn: sqlite3.Connection, document: tuple[int, Path]
) -> None:
    document_id, path = document
    replace_chunks(conn, document_id, _chunks(path, 40), CHUNK_METHOD)
    ids_before = [c.id for c in load_chunks(conn, document_id)]

    update = replace_chunks(conn, document_id, _chunks(path, 40), CHUNK_METHOD)

    assert update.replaced is False
    assert [c.id for c in load_chunks(conn, document_id)] == ids_before


def test_changed_chunks_replace_old_rows_and_their_vectors(
    conn: sqlite3.Connection, document: tuple[int, Path]
) -> None:
    document_id, path = document
    replace_chunks(conn, document_id, _chunks(path, 40), CHUNK_METHOD)
    old_ids = [c.id for c in load_chunks(conn, document_id)]
    table = ensure_vector_table(conn, "test-model", 3)
    insert_embeddings(conn, table, [(chunk_id, [1.0, 0.0, 0.0]) for chunk_id in old_ids])

    update = replace_chunks(conn, document_id, _chunks(path, 2000), CHUNK_METHOD)

    assert update.replaced is True
    assert len(load_chunks(conn, document_id)) == 1
    # SQLite may reuse row IDs, so stale vectors must be gone, not merely orphaned.
    assert nearest(conn, table, [1.0, 0.0, 0.0], limit=10) == []


def test_changed_method_replaces_chunks(
    conn: sqlite3.Connection, document: tuple[int, Path]
) -> None:
    document_id, path = document
    replace_chunks(conn, document_id, _chunks(path, 2000), "older-method")
    update = replace_chunks(conn, document_id, _chunks(path, 2000), CHUNK_METHOD)

    assert update.replaced is True
    assert {c.chunk_method for c in load_chunks(conn, document_id)} == {CHUNK_METHOD}


def test_fts_index_follows_stored_chunks(
    conn: sqlite3.Connection, document: tuple[int, Path]
) -> None:
    document_id, path = document
    replace_chunks(conn, document_id, _chunks(path, 2000), CHUNK_METHOD)

    rows = conn.execute(
        "SELECT rowid FROM chunk_fts WHERE chunk_fts MATCH ?", ('"agreed to meet"',)
    ).fetchall()
    assert [r["rowid"] for r in rows] == [c.id for c in load_chunks(conn, document_id)]
