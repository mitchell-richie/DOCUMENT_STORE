"""Document dates (STORY-4.12).

document.doc_date is the date a document was written or sent, as
YYYY-MM-DD, and doc_date_source records where it came from:

- manual: set by the user. Never replaced automatically.
- email_sent_at: the date part of the email's sent_at. Applied by
  apply_email_dates, which email persistence (STORY-5.2) calls after
  storing messages.

A source of higher precedence (DATE_SOURCE_PRECEDENCE) is never replaced by
a lower one. Every change is recorded in document_date_change.

No date is guessed from document text, filenames, or PDF metadata: in the
corpus these are dates of events referred to, or of when a PDF was made,
not of the document itself. EPIC-6 extraction may propose dates for review.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from datetime import UTC, date, datetime

from document_store.constants import DATE_SOURCE_PRECEDENCE

log = logging.getLogger(__name__)

MANUAL = "manual"
EMAIL_SENT_AT = "email_sent_at"


@dataclass(frozen=True)
class UndatedDocument:
    document_id: int
    doc_class: str
    title: str


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _validate_date(value: str) -> None:
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise ValueError(f"date must be YYYY-MM-DD: {value!r}") from None
    if parsed.isoformat() != value:
        raise ValueError(f"date must be YYYY-MM-DD: {value!r}")


def _write(
    conn: sqlite3.Connection,
    document_id: int,
    current: sqlite3.Row,
    new_date: str | None,
    new_source: str | None,
    reason: str,
    timestamp: str,
) -> bool:
    """Set the date and audit it, if it differs. Caller owns the transaction."""
    if (current["doc_date"], current["doc_date_source"]) == (new_date, new_source):
        return False
    conn.execute(
        "UPDATE document SET doc_date = ?, doc_date_source = ? WHERE id = ?",
        (new_date, new_source, document_id),
    )
    conn.execute(
        "INSERT INTO document_date_change "
        "(document_id, from_date, from_source, to_date, to_source, reason, changed_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            document_id, current["doc_date"], current["doc_date_source"],
            new_date, new_source, reason, timestamp,
        ),
    )
    return True


def _email_date(conn: sqlite3.Connection, document_id: int) -> str | None:
    row = conn.execute(
        "SELECT substr(sent_at, 1, 10) AS day FROM email_message "
        "WHERE document_id = ? AND sent_at IS NOT NULL",
        (document_id,),
    ).fetchone()
    return row["day"] if row is not None else None


def set_manual_date(
    conn: sqlite3.Connection,
    document_id: int,
    value: str | None,
    reason: str,
    now: str | None = None,
) -> bool:
    """Set a document's date by hand, or clear a manual date with value None.

    Clearing falls back to the automatic date, if the document has one.
    Returns True if anything changed.

    Raises:
        ValueError: for a malformed date, an empty reason, a missing
            document, or clearing a date that was not set by hand.
    """
    if value is not None:
        _validate_date(value)
    if not reason.strip():
        raise ValueError("a reason is required to change a document's date")
    timestamp = now or _now()

    with conn:
        current = conn.execute(
            "SELECT doc_date, doc_date_source FROM document WHERE id = ?", (document_id,)
        ).fetchone()
        if current is None:
            raise ValueError(f"No document with id {document_id}")

        if value is not None:
            return _write(conn, document_id, current, value, MANUAL, reason, timestamp)

        if current["doc_date_source"] != MANUAL:
            raise ValueError(f"document {document_id} has no manual date to clear")
        fallback = _email_date(conn, document_id)
        source = EMAIL_SENT_AT if fallback is not None else None
        return _write(conn, document_id, current, fallback, source, reason, timestamp)


def apply_email_dates(conn: sqlite3.Connection, now: str | None = None) -> int:
    """Set doc_date from sent_at for email documents without a higher-precedence date.

    Idempotent: documents whose date already matches are not touched.
    Returns the number of documents changed.
    """
    timestamp = now or _now()
    changed = 0
    with conn:
        rows = conn.execute(
            "SELECT d.id, d.doc_date, d.doc_date_source, substr(m.sent_at, 1, 10) AS day "
            "FROM document d JOIN email_message m ON m.document_id = d.id "
            "WHERE m.sent_at IS NOT NULL ORDER BY d.id"
        ).fetchall()
        for row in rows:
            source = row["doc_date_source"]
            if source is not None and (
                DATE_SOURCE_PRECEDENCE[source] > DATE_SOURCE_PRECEDENCE[EMAIL_SENT_AT]
            ):
                continue
            try:
                _validate_date(row["day"])
            except ValueError:
                log.warning("document %s: sent_at is not an ISO date; date not set", row["id"])
                continue
            if _write(conn, row["id"], row, row["day"], EMAIL_SENT_AT, "email sent_at", timestamp):
                changed += 1
    if changed:
        log.info("set %d document date(s) from email sent_at", changed)
    return changed


def list_undated(conn: sqlite3.Connection) -> list[UndatedDocument]:
    """Top-level documents with no date, by title."""
    rows = conn.execute(
        "SELECT id, doc_class, title FROM document "
        "WHERE doc_date IS NULL AND parent_id IS NULL ORDER BY title, id"
    ).fetchall()
    return [
        UndatedDocument(document_id=row["id"], doc_class=row["doc_class"], title=row["title"] or "")
        for row in rows
    ]
