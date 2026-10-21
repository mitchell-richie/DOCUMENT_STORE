"""Tests for the chunking run (STORY-4.3, STORY-4.4, STORY-4.10)."""

import shutil
import sqlite3
from pathlib import Path

from conftest import LOW_CONFIDENCE_TEXT, LowConfidenceScan, NoEngine
from document_store.chunking.pipeline import ChunkSettings, chunk_documents
from document_store.extract.ocr import OcrCache
from document_store.ingest.pipeline import ingest_folder

SETTINGS = ChunkSettings(max_chars=2000, overlap_chars=200, ocr_threshold=0.6)


def _chunk_counts(conn: sqlite3.Connection) -> dict[str, int]:
    rows = conn.execute(
        "SELECT d.title, COUNT(c.id) AS n FROM document d "
        "LEFT JOIN chunk c ON c.document_id = d.id GROUP BY d.id ORDER BY d.title"
    ).fetchall()
    return {row["title"]: row["n"] for row in rows}


def _search(conn: sqlite3.Connection, query: str) -> list[str]:
    rows = conn.execute(
        "SELECT d.title FROM chunk_fts f JOIN chunk c ON c.id = f.rowid "
        "JOIN document d ON d.id = c.document_id WHERE chunk_fts MATCH ? ORDER BY rank",
        (query,),
    ).fetchall()
    return [row["title"] for row in rows]


def test_bank_statement_on_external_route_gets_no_chunks(
    conn, classifier, router, originals: Path, fixtures_dir: Path, tmp_path: Path
) -> None:
    (originals / "statements").mkdir()
    shutil.copy(
        fixtures_dir / "bank_statement_synthetic_2024-01.pdf",
        originals / "statements" / "bank_statement_synthetic_2024-01.pdf",
    )
    ingest_folder(conn, classifier, router, originals, originals)

    summary = chunk_documents(conn, NoEngine(), OcrCache(tmp_path / "cache"), SETTINGS)

    assert summary.errors == []
    assert summary.documents_processed == 2  # order.pdf and letter.docx
    assert _chunk_counts(conn) == {
        "bank_statement_synthetic_2024-01.pdf": 0,
        "letter.docx": 1,
        "order.pdf": 1,
    }
    assert conn.execute(
        "SELECT COUNT(*) FROM chunk c JOIN document d ON d.id = c.document_id "
        "WHERE d.processing_route NOT IN ('local_only', 'standard')"
    ).fetchone()[0] == 0


def test_index_only_document_gets_no_chunks(
    conn, classifier, router, originals: Path, tmp_path: Path
) -> None:
    ingest_folder(conn, classifier, router, originals, originals)
    conn.execute("UPDATE document SET processing_route = 'index_only' WHERE title = 'order.pdf'")

    chunk_documents(conn, NoEngine(), OcrCache(tmp_path / "cache"), SETTINGS)

    assert _chunk_counts(conn)["order.pdf"] == 0


def test_exact_phrase_and_punctuated_name_are_searchable(
    conn, classifier, router, originals: Path, tmp_path: Path
) -> None:
    ingest_folder(conn, classifier, router, originals, originals)
    chunk_documents(conn, NoEngine(), OcrCache(tmp_path / "cache"), SETTINGS)

    assert _search(conn, '"agreed to meet on 3 May 2024"') == ["order.pdf"]
    assert _search(conn, '"second numbered paragraph"') == ["letter.docx"]
    assert _search(conn, "nonexistent") == []


def test_scanned_pdf_is_chunked_from_cached_ocr_with_confidence(
    conn, low_confidence_scan: LowConfidenceScan
) -> None:
    summary = chunk_documents(conn, NoEngine(), low_confidence_scan.cache, SETTINGS)

    assert summary.errors == []
    row = conn.execute(
        "SELECT text, page_start, ocr_confidence FROM chunk WHERE document_id = ?",
        (low_confidence_scan.document_id,),
    ).fetchone()
    assert row["text"] == LOW_CONFIDENCE_TEXT
    assert row["page_start"] == 1
    assert row["ocr_confidence"] == 0.31


def test_rerun_changes_nothing(conn, classifier, router, originals: Path, tmp_path: Path) -> None:
    ingest_folder(conn, classifier, router, originals, originals)
    cache = OcrCache(tmp_path / "cache")
    chunk_documents(conn, NoEngine(), cache, SETTINGS)

    summary = chunk_documents(conn, NoEngine(), cache, SETTINGS)

    assert summary.documents_changed == 0
    assert summary.chunks_stored == 2


def test_missing_original_is_recorded_as_failure(
    conn, classifier, router, originals: Path, tmp_path: Path
) -> None:
    ingest_folder(conn, classifier, router, originals, originals)
    (originals / "in_camera" / "order.pdf").unlink()

    summary = chunk_documents(conn, NoEngine(), OcrCache(tmp_path / "cache"), SETTINGS)

    assert [title for title, _ in summary.errors] == ["order.pdf"]
    assert summary.documents_processed == 1
