"""Chunk persistence (STORY-4.3).

Stores a document's chunks with ordinal, page range, character offsets, and
the chunking method. Re-chunking is idempotent: if the new chunks are the
same as the stored ones, nothing is written and chunk IDs are kept, so
existing embeddings stay valid. Otherwise the old chunks are replaced and
their vectors removed from every embedding table (vector tables carry no
foreign key to chunk; see Architecture Section 7.4).
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass

from document_store.chunking.chunker import Chunk
from document_store.db.vector import delete_embeddings, list_vector_tables

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class ChunkUpdate:
    document_id: int
    stored: int  # chunks now stored for the document
    replaced: bool  # True if the stored set changed


@dataclass(frozen=True)
class StoredChunk:
    id: int
    ordinal: int
    text: str
    char_start: int
    char_end: int
    page_start: int | None
    page_end: int | None
    chunk_method: str
    ocr_confidence: float | None


def load_chunks(conn: sqlite3.Connection, document_id: int) -> list[StoredChunk]:
    """Return a document's stored chunks in ordinal order."""
    rows = conn.execute(
        "SELECT id, ordinal, text, char_start, char_end, page_start, page_end, "
        "chunk_method, ocr_confidence FROM chunk WHERE document_id = ? ORDER BY ordinal",
        (document_id,),
    ).fetchall()
    return [StoredChunk(**dict(row)) for row in rows]


def delete_document_chunks(conn: sqlite3.Connection, document_id: int) -> int:
    """Delete a document's chunks and their vectors. Caller owns the transaction.

    FTS5 entries go with the chunks by trigger, and rows that cite a chunk
    (entity mentions, event evidence) by foreign-key cascade. Vector tables
    carry no foreign key, so vectors are removed from every table here.
    Returns the number of chunks deleted.
    """
    ids = [
        row["id"]
        for row in conn.execute("SELECT id FROM chunk WHERE document_id = ?", (document_id,))
    ]
    if ids:
        for table in list_vector_tables(conn):
            delete_embeddings(conn, table, ids)
        conn.execute("DELETE FROM chunk WHERE document_id = ?", (document_id,))
    return len(ids)


def _same(stored: Sequence[StoredChunk], chunks: Sequence[Chunk], method: str) -> bool:
    if len(stored) != len(chunks):
        return False
    return all(
        old.chunk_method == method
        and (old.ordinal, old.text, old.char_start, old.char_end, old.page_start, old.page_end,
             old.ocr_confidence)
        == (new.ordinal, new.text, new.char_start, new.char_end, new.page_start, new.page_end,
            new.ocr_confidence)
        for old, new in zip(stored, chunks, strict=True)
    )


def replace_chunks(
    conn: sqlite3.Connection,
    document_id: int,
    chunks: Sequence[Chunk],
    method: str,
) -> ChunkUpdate:
    """Store chunks for a document, replacing any that differ."""
    with conn:
        stored = load_chunks(conn, document_id)
        if _same(stored, chunks, method):
            return ChunkUpdate(document_id=document_id, stored=len(stored), replaced=False)

        delete_document_chunks(conn, document_id)

        conn.executemany(
            "INSERT INTO chunk (document_id, ordinal, page_start, page_end, text, "
            "char_start, char_end, chunk_method, ocr_confidence) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    document_id,
                    chunk.ordinal,
                    chunk.page_start,
                    chunk.page_end,
                    chunk.text,
                    chunk.char_start,
                    chunk.char_end,
                    method,
                    chunk.ocr_confidence,
                )
                for chunk in chunks
            ],
        )
    log.info(
        "document %s: stored %d chunk(s), replacing %d", document_id, len(chunks), len(stored)
    )
    return ChunkUpdate(document_id=document_id, stored=len(chunks), replaced=True)
