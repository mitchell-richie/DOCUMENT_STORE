"""Documents whose content a processing stage may read.

Shared by the OCR and chunking stages: lists top-level documents on a
content route (Section 7.3.1) with a given file type, and finds a copy of
the original whose content still matches the registered hash.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from document_store.constants import CONTENT_ROUTES
from document_store.ingest.register import sha256_of

PDF_MIME_TYPE = "application/pdf"
DOCX_MIME_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
IMAGE_MIME_PREFIX = "image/"


@dataclass(frozen=True)
class Candidate:
    document_id: int
    title: str
    source_file_id: int
    sha256: str
    mime_type: str


def list_candidates(conn: sqlite3.Connection, mime_types: Iterable[str]) -> list[Candidate]:
    """Top-level documents on a content route whose MIME type matches.

    A MIME type ending in "/" matches the whole family (for example "image/").
    """
    routes = sorted(CONTENT_ROUTES)
    clauses: list[str] = []
    params: list[str] = list(routes)
    for mime in mime_types:
        if mime.endswith("/"):
            clauses.append("s.mime_type LIKE ?")
            params.append(mime + "%")
        else:
            clauses.append("s.mime_type = ?")
            params.append(mime)
    route_placeholders = ", ".join("?" for _ in routes)
    rows = conn.execute(
        "SELECT d.id AS document_id, d.title, s.id AS source_file_id, s.sha256, s.mime_type "
        "FROM document d JOIN source_file s ON s.id = d.source_file_id "
        f"WHERE d.parent_id IS NULL AND d.processing_route IN ({route_placeholders}) "
        f"AND ({' OR '.join(clauses)}) ORDER BY d.id",
        params,
    ).fetchall()
    return [
        Candidate(
            document_id=row["document_id"],
            title=row["title"] or f"document {row['document_id']}",
            source_file_id=row["source_file_id"],
            sha256=row["sha256"],
            mime_type=row["mime_type"],
        )
        for row in rows
    ]


def find_original(conn: sqlite3.Connection, candidate: Candidate) -> Path | None:
    """Return a recorded location whose content still matches the registered hash."""
    rows = conn.execute(
        "SELECT path FROM source_file_location WHERE source_file_id = ? ORDER BY id",
        (candidate.source_file_id,),
    ).fetchall()
    for row in rows:
        path = Path(row["path"])
        if path.is_file() and sha256_of(path) == candidate.sha256:
            return path
    return None
