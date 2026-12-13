"""Tests for document dates (STORY-4.12)."""

import sqlite3
from pathlib import Path

import pytest

from conftest import NoEngine
from document_store.chunking.pipeline import ChunkSettings, chunk_documents
from document_store.constants import DATE_SOURCES
from document_store.db.connection import connect
from document_store.db.migrate import migrate
from document_store.extract.ocr import OcrCache
from document_store.ingest.dates import (
    EMAIL_SENT_AT,
    MANUAL,
    apply_email_dates,
    list_undated,
    set_manual_date,
)
from document_store.ingest.pipeline import ingest_folder
from document_store.ingest.review_cli import EXIT_ERROR, EXIT_OK, main
from document_store.search.service import MODE_KEYWORD, SearchFilters, search

NOW = "2026-12-13T10:00:00+00:00"


def _document(conn: sqlite3.Connection, document_id: int, title: str = "doc.pdf") -> int:
    conn.execute(
        "INSERT INTO source_file (id, sha256, size_bytes, imported_at) "
        "VALUES (?, ?, 1, '2025-01-01T00:00:00+00:00')",
        (document_id, f"hash-{document_id}"),
    )
    conn.execute(
        "INSERT INTO document (id, source_file_id, title, doc_class, processing_route, "
        "created_at) VALUES (?, ?, ?, 'correspondence', 'standard', "
        "'2025-01-01T00:00:00+00:00')",
        (document_id, document_id, title),
    )
    conn.commit()
    return document_id


def _email(conn: sqlite3.Connection, document_id: int, sent_at: str | None) -> int:
    _document(conn, document_id, f"message-{document_id}.eml")
    conn.execute(
        "INSERT INTO email_message (document_id, sent_at) VALUES (?, ?)", (document_id, sent_at)
    )
    conn.commit()
    return document_id


def _date(conn: sqlite3.Connection, document_id: int) -> tuple[str | None, str | None]:
    row = conn.execute(
        "SELECT doc_date, doc_date_source FROM document WHERE id = ?", (document_id,)
    ).fetchone()
    return row["doc_date"], row["doc_date_source"]


def _audit(conn: sqlite3.Connection, document_id: int) -> list[tuple]:
    rows = conn.execute(
        "SELECT from_date, from_source, to_date, to_source, reason FROM document_date_change "
        "WHERE document_id = ? ORDER BY id",
        (document_id,),
    ).fetchall()
    return [tuple(row) for row in rows]


# -- Schema -----------------------------------------------------------------


@pytest.mark.parametrize(
    "doc_date, source",
    [
        ("2024-05-03", None),
        (None, "manual"),
        ("2024-02-30", "manual"),
        ("2024-5-3", "manual"),
        ("2024-05-03T10:00:00", "manual"),
        ("2024-05-03", "guessed"),
    ],
)
def test_schema_rejects_inconsistent_dates(
    conn: sqlite3.Connection, doc_date: str | None, source: str | None
) -> None:
    document_id = _document(conn, 1)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "UPDATE document SET doc_date = ?, doc_date_source = ? WHERE id = ?",
            (doc_date, source, document_id),
        )


@pytest.mark.parametrize("source", sorted(DATE_SOURCES))
def test_schema_accepts_every_known_source(conn: sqlite3.Connection, source: str) -> None:
    document_id = _document(conn, 1)
    conn.execute(
        "UPDATE document SET doc_date = '2024-05-03', doc_date_source = ? WHERE id = ?",
        (source, document_id),
    )
    conn.execute(
        "INSERT INTO document_date_change (document_id, to_date, to_source, reason, changed_at) "
        "VALUES (?, '2024-05-03', ?, 'test', ?)",
        (document_id, source, NOW),
    )


# -- Manual dates -----------------------------------------------------------


def test_manual_date_is_set_and_audited(conn: sqlite3.Connection) -> None:
    document_id = _document(conn, 1)

    assert set_manual_date(conn, document_id, "2024-05-03", "date in letterhead", now=NOW)

    assert _date(conn, document_id) == ("2024-05-03", MANUAL)
    assert _audit(conn, document_id) == [
        (None, None, "2024-05-03", MANUAL, "date in letterhead")
    ]


def test_setting_the_same_date_changes_nothing(conn: sqlite3.Connection) -> None:
    document_id = _document(conn, 1)
    set_manual_date(conn, document_id, "2024-05-03", "first", now=NOW)

    assert not set_manual_date(conn, document_id, "2024-05-03", "again", now=NOW)
    assert len(_audit(conn, document_id)) == 1


@pytest.mark.parametrize(
    "value, reason, message",
    [
        ("03/05/2024", "r", "YYYY-MM-DD"),
        ("20240503", "r", "YYYY-MM-DD"),
        ("2024-02-30", "r", "YYYY-MM-DD"),
        ("2024-05-03", "  ", "reason"),
    ],
)
def test_invalid_manual_dates_are_rejected(
    conn: sqlite3.Connection, value: str, reason: str, message: str
) -> None:
    document_id = _document(conn, 1)
    with pytest.raises(ValueError, match=message):
        set_manual_date(conn, document_id, value, reason)
    assert _date(conn, document_id) == (None, None)


def test_missing_document_is_rejected(conn: sqlite3.Connection) -> None:
    with pytest.raises(ValueError, match="No document"):
        set_manual_date(conn, 99, "2024-05-03", "reason")


def test_manual_date_overrides_email_date_and_survives_reapplying(
    conn: sqlite3.Connection,
) -> None:
    document_id = _email(conn, 1, "2024-05-03T22:30:00+00:00")
    apply_email_dates(conn, now=NOW)

    set_manual_date(conn, document_id, "2024-05-04", "sent after midnight local time", now=NOW)
    assert apply_email_dates(conn, now=NOW) == 0

    assert _date(conn, document_id) == ("2024-05-04", MANUAL)


def test_clearing_a_manual_date_restores_the_email_date(conn: sqlite3.Connection) -> None:
    document_id = _email(conn, 1, "2024-05-03T22:30:00+00:00")
    apply_email_dates(conn, now=NOW)
    set_manual_date(conn, document_id, "2024-05-04", "correction", now=NOW)

    assert set_manual_date(conn, document_id, None, "correction was wrong", now=NOW)

    assert _date(conn, document_id) == ("2024-05-03", EMAIL_SENT_AT)
    assert _audit(conn, document_id)[-1] == (
        "2024-05-04", MANUAL, "2024-05-03", EMAIL_SENT_AT, "correction was wrong"
    )


def test_clearing_a_manual_date_without_an_email_date_leaves_it_undated(
    conn: sqlite3.Connection,
) -> None:
    document_id = _document(conn, 1)
    set_manual_date(conn, document_id, "2024-05-03", "guess", now=NOW)

    set_manual_date(conn, document_id, None, "not sure", now=NOW)

    assert _date(conn, document_id) == (None, None)


def test_clearing_requires_a_manual_date(conn: sqlite3.Connection) -> None:
    document_id = _email(conn, 1, "2024-05-03T10:00:00+00:00")
    apply_email_dates(conn, now=NOW)

    with pytest.raises(ValueError, match="no manual date"):
        set_manual_date(conn, document_id, None, "reason")
    assert _date(conn, document_id) == ("2024-05-03", EMAIL_SENT_AT)


# -- Email dates ------------------------------------------------------------


def test_email_documents_take_the_date_part_of_sent_at(conn: sqlite3.Connection) -> None:
    email = _email(conn, 1, "2024-05-03T22:30:00+00:00")
    other = _document(conn, 2)

    assert apply_email_dates(conn, now=NOW) == 1

    assert _date(conn, email) == ("2024-05-03", EMAIL_SENT_AT)
    assert _audit(conn, email) == [(None, None, "2024-05-03", EMAIL_SENT_AT, "email sent_at")]
    assert _date(conn, other) == (None, None)


def test_applying_email_dates_is_idempotent(conn: sqlite3.Connection) -> None:
    email = _email(conn, 1, "2024-05-03T22:30:00+00:00")
    apply_email_dates(conn, now=NOW)

    assert apply_email_dates(conn, now=NOW) == 0
    assert len(_audit(conn, email)) == 1


def test_a_changed_sent_at_updates_the_email_date(conn: sqlite3.Connection) -> None:
    email = _email(conn, 1, "2024-05-03T22:30:00+00:00")
    apply_email_dates(conn, now=NOW)
    conn.execute("UPDATE email_message SET sent_at = '2024-05-02T08:00:00+00:00'")
    conn.commit()

    assert apply_email_dates(conn, now=NOW) == 1
    assert _date(conn, email) == ("2024-05-02", EMAIL_SENT_AT)


def test_emails_without_a_usable_sent_at_are_skipped(
    conn: sqlite3.Connection, caplog: pytest.LogCaptureFixture
) -> None:
    missing = _email(conn, 1, None)
    malformed = _email(conn, 2, "Fri, 3 May 2024 22:30:00 +0000")
    good = _email(conn, 3, "2024-05-03T22:30:00+00:00")

    assert apply_email_dates(conn, now=NOW) == 1

    assert _date(conn, missing) == (None, None)
    assert _date(conn, malformed) == (None, None)
    assert _date(conn, good) == ("2024-05-03", EMAIL_SENT_AT)
    assert f"document {malformed}: sent_at is not an ISO date" in caplog.text
    assert "Fri, 3 May" not in caplog.text


def test_list_undated(conn: sqlite3.Connection) -> None:
    _document(conn, 1, "b.pdf")
    _document(conn, 2, "a.pdf")
    dated = _document(conn, 3, "c.pdf")
    set_manual_date(conn, dated, "2024-05-03", "reason")

    assert [(d.document_id, d.title) for d in list_undated(conn)] == [(2, "a.pdf"), (1, "b.pdf")]


# -- Search over fixture documents ------------------------------------------


def test_date_filtered_search_returns_dated_fixture_documents(
    conn: sqlite3.Connection, classifier, router, originals: Path, tmp_path: Path
) -> None:
    ingest_folder(conn, classifier, router, originals, originals)
    chunk_documents(
        conn, NoEngine(), OcrCache(tmp_path / "cache"),
        ChunkSettings(max_chars=2000, overlap_chars=200, ocr_threshold=0.6),
    )
    letter = conn.execute("SELECT id FROM document WHERE title = 'letter.docx'").fetchone()[0]
    order = conn.execute("SELECT id FROM document WHERE title = 'order.pdf'").fetchone()[0]
    set_manual_date(conn, letter, "2024-03-10", "date in the letter")
    email = _email(conn, 100, "2024-04-02T09:15:00+00:00")
    conn.execute(
        "INSERT INTO chunk (document_id, ordinal, text, char_start, char_end, chunk_method) "
        "VALUES (?, 0, 'Reply about the numbered paragraph and page 1.', 0, 46, 'test')",
        (email,),
    )
    conn.commit()
    apply_email_dates(conn)

    def documents(filters: SearchFilters) -> set[int]:
        results = search(conn, "numbered page", mode=MODE_KEYWORD, filters=filters)
        return {result.document_id for result in results}

    assert documents(SearchFilters()) == {letter, order, email}
    assert documents(SearchFilters(date_from="2024-01-01")) == {letter, email}
    assert documents(SearchFilters(date_from="2024-04-01")) == {email}
    assert documents(SearchFilters(date_to="2024-03-31")) == {letter}

    [result] = search(
        conn, "numbered", mode=MODE_KEYWORD, filters=SearchFilters(date_to="2024-03-31")
    )
    assert (result.doc_date, result.doc_date_source) == ("2024-03-10", MANUAL)


# -- Review CLI -------------------------------------------------------------


@pytest.fixture
def project(config_file: Path, tmp_path: Path) -> str:
    connection = connect(tmp_path / "case.sqlite")
    try:
        migrate(connection)
        _document(connection, 1, "letter.pdf")
        _document(connection, 2, "filing.pdf")
    finally:
        connection.close()
    return str(config_file)


def _stored_date(tmp_path: Path, document_id: int) -> tuple[str | None, str | None]:
    connection = connect(tmp_path / "case.sqlite")
    try:
        return _date(connection, document_id)
    finally:
        connection.close()


def test_cli_sets_and_clears_a_date(project: str, tmp_path: Path, capsys) -> None:
    assert main(["--config", project, "set-date", "1", "2024-05-03", "--reason", "header"]) == 0
    assert capsys.readouterr().out.strip() == "date set"
    assert _stored_date(tmp_path, 1) == ("2024-05-03", MANUAL)

    assert main(["--config", project, "set-date", "1", "--clear", "--reason", "wrong"]) == 0
    assert capsys.readouterr().out.strip() == "manual date cleared"
    assert _stored_date(tmp_path, 1) == (None, None)


def test_cli_lists_undated_documents(project: str, capsys) -> None:
    main(["--config", project, "set-date", "1", "2024-05-03", "--reason", "header"])
    capsys.readouterr()

    assert main(["--config", project, "undated"]) == EXIT_OK
    assert capsys.readouterr().out.splitlines() == ["2\tcorrespondence\tfiling.pdf"]


def test_cli_reports_an_invalid_date(project: str, capsys) -> None:
    code = main(["--config", project, "set-date", "1", "3 May 2024", "--reason", "header"])
    assert code == EXIT_ERROR
    assert "YYYY-MM-DD" in capsys.readouterr().err


@pytest.mark.parametrize(
    "args",
    [
        ["set-date", "1", "--reason", "neither"],
        ["set-date", "1", "2024-05-03", "--clear", "--reason", "both"],
        ["set-date", "1", "2024-05-03"],
    ],
)
def test_cli_usage_errors(project: str, args: list[str], capsys) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["--config", project, *args])
    assert exit_info.value.code == 2
