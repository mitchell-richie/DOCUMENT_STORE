"""Document records: one top-level document per source file.

Automatic changes (ingestion) can only make a route more restrictive.
Downgrades are manual and require acknowledgment of the risk.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime

from document_store.chunking.persist import delete_document_chunks
from document_store.constants import CONTENT_ROUTES, PROCESSING_ROUTES, ROUTE_RESTRICTIVENESS

log = logging.getLogger(__name__)


DOWNGRADE_WARNING = (
    "Downgrading this document's processing route may allow its content to be "
    "processed in a less restricted way, including cloud services where the new "
    "route permits them. Confirm the document may be handled this way before "
    "proceeding."
)


class RiskAcknowledgementRequired(Exception):
    """Raised when a downgrade is requested without acknowledging the risk."""


@dataclass(frozen=True)
class DocumentResult:
    document_id: int
    created: bool
    route_changed: bool


def most_restrictive(routes: list[str]) -> str:
    """Return the most restrictive route in a list."""
    if not routes:
        raise ValueError("at least one route is required")
    for route in routes:
        if route not in PROCESSING_ROUTES:
            raise ValueError(f"Unrecognised processing_route {route!r}")
    return max(routes, key=ROUTE_RESTRICTIVENESS.__getitem__)


def _remove_content_if_leaving_content_route(
    conn: sqlite3.Connection, document_id: int, current: str, new_route: str
) -> None:
    """Delete derived content when a document moves off a content route (STORY-4.11).

    Documents on `external` and `index_only` must hold no chunks, FTS
    entries, or vectors. Called inside the transaction that changes the
    route, so the two take effect together. Moving back onto a content route
    restores nothing; the next chunk and embed runs rebuild the data.
    """
    if current in CONTENT_ROUTES and new_route not in CONTENT_ROUTES:
        removed = delete_document_chunks(conn, document_id)
        if removed:
            log.info(
                "document %s moved to %s: removed %d chunk(s) and their vectors",
                document_id, new_route, removed,
            )


def _now() -> str:
    return datetime.now(UTC).isoformat()


def create_or_update_document(
    conn: sqlite3.Connection,
    source_file_id: int,
    doc_class: str,
    route: str,
    title: str,
    now: str | None = None,
) -> DocumentResult:
    """Create the top-level document for a source file, or upgrade its route.

    If a document already exists, the route becomes the more restrictive of
    the existing route and the incoming route. A less restrictive incoming
    route is ignored: automatic changes never downgrade.

    When an upgrade occurs, doc_class and title are replaced with the values
    from the registration that caused the upgrade, so the title always
    reflects whichever location made the document most restrictive,
    regardless of ingestion order.
    """
    timestamp = now or _now()
    with conn:
        row = conn.execute(
            "SELECT id, doc_class, processing_route FROM document "
            "WHERE source_file_id = ? AND parent_id IS NULL",
            (source_file_id,),
        ).fetchone()

        if row is None:
            cursor = conn.execute(
                "INSERT INTO document (source_file_id, title, doc_class, processing_route, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (source_file_id, title, doc_class, route, timestamp),
            )
            assert cursor.lastrowid is not None
            return DocumentResult(document_id=cursor.lastrowid, created=True, route_changed=False)

        document_id = row["id"]
        current = row["processing_route"]
        effective = most_restrictive([current, route])

        if ROUTE_RESTRICTIVENESS[effective] <= ROUTE_RESTRICTIVENESS[current]:
            return DocumentResult(document_id=document_id, created=False, route_changed=False)

        has_manual_class = conn.execute(
            "SELECT 1 FROM document_class_change WHERE document_id = ? LIMIT 1",
            (document_id,),
        ).fetchone() is not None

        if has_manual_class:
            # A manual classification decision is sticky: only the route moves.
            conn.execute(
                "UPDATE document SET processing_route = ? WHERE id = ?",
                (effective, document_id),
            )
        else:
            conn.execute(
                "UPDATE document SET processing_route = ?, doc_class = ?, title = ? WHERE id = ?",
                (effective, doc_class, title, document_id),
            )
        _remove_content_if_leaving_content_route(conn, document_id, current, effective)
        conn.execute(
            "INSERT INTO document_route_change "
            "(document_id, from_route, to_route, change_kind, is_downgrade, "
            " risk_acknowledged, reason, changed_at) "
            "VALUES (?, ?, ?, 'automatic', 0, 0, 'duplicate or re-ingestion at a more "
            "restrictive location', ?)",
            (document_id, current, effective, timestamp),
        )
        log.info("document %s upgraded from %s to %s", document_id, current, effective)
        return DocumentResult(document_id=document_id, created=False, route_changed=True)


def _apply_route_change(
    conn: sqlite3.Connection,
    document_id: int,
    current: str,
    new_route: str,
    reason: str,
    risk_acknowledged: bool,
    timestamp: str,
    placeholder_transition: bool = False,
) -> None:
    """Change a route and audit it. Caller owns the transaction.

    A placeholder transition (leaving the unclassified default) may lower the
    route without acknowledgment. It is still audited as a downgrade.

    Raises:
        RiskAcknowledgementRequired: for a downgrade without acknowledgment,
            unless it is a placeholder transition.
    """
    is_downgrade = ROUTE_RESTRICTIVENESS[new_route] < ROUTE_RESTRICTIVENESS[current]
    if is_downgrade and not risk_acknowledged and not placeholder_transition:
        raise RiskAcknowledgementRequired(DOWNGRADE_WARNING)

    conn.execute(
        "UPDATE document SET processing_route = ? WHERE id = ?",
        (new_route, document_id),
    )
    _remove_content_if_leaving_content_route(conn, document_id, current, new_route)
    conn.execute(
        "INSERT INTO document_route_change "
        "(document_id, from_route, to_route, change_kind, is_downgrade, "
        " risk_acknowledged, reason, changed_at) "
        "VALUES (?, ?, ?, 'manual', ?, ?, ?, ?)",
        (
            document_id,
            current,
            new_route,
            int(is_downgrade),
            int(is_downgrade and risk_acknowledged),
            reason,
            timestamp,
        ),
    )


def change_route(
    conn: sqlite3.Connection,
    document_id: int,
    new_route: str,
    reason: str,
    risk_acknowledged: bool = False,
    now: str | None = None,
) -> bool:
    """Manually change a document's route. Returns True if the route changed."""
    if new_route not in PROCESSING_ROUTES:
        raise ValueError(f"Unrecognised processing_route {new_route!r}")

    timestamp = now or _now()
    with conn:
        row = conn.execute(
            "SELECT processing_route FROM document WHERE id = ?", (document_id,)
        ).fetchone()
        if row is None:
            raise ValueError(f"No document with id {document_id}")
        current = row["processing_route"]
        if new_route == current:
            return False
        _apply_route_change(
            conn, document_id, current, new_route, reason, risk_acknowledged, timestamp
        )
        return True