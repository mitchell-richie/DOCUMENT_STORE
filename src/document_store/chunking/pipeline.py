"""Chunking run over registered documents (STORY-4.3, STORY-4.10).

For every top-level document on a content route (local_only or standard),
extracts its text, builds the canonical text and structure map, chunks it,
and stores the chunks. Documents on the external and index_only routes are
never candidates, so they never receive chunks.

OCR results come from the OCR cache where present; a page not yet cached is
OCR'd here, so the stage does not depend on an earlier OCR run.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from document_store.chunking.chunker import CHUNK_METHOD, chunk_document
from document_store.chunking.persist import ChunkUpdate, replace_chunks
from document_store.chunking.structure import detect_structure
from document_store.chunking.text import DocumentText, from_docx, from_image, from_pdf
from document_store.extract.base import DEFAULT_MIN_TEXT_CHARS
from document_store.extract.docx import DocxExtractor
from document_store.extract.errors import ExtractionError
from document_store.extract.image import ImageExtractor
from document_store.extract.ocr import OcrCache, OcrEngine
from document_store.extract.pdf import PdfExtractor
from document_store.ingest.candidates import (
    DOCX_MIME_TYPE,
    IMAGE_MIME_PREFIX,
    PDF_MIME_TYPE,
    Candidate,
    find_original,
    list_candidates,
)

log = logging.getLogger(__name__)

CHUNKABLE_MIME_TYPES = (PDF_MIME_TYPE, DOCX_MIME_TYPE, IMAGE_MIME_PREFIX)
EXPECTED_ERRORS = (ExtractionError, OSError, ValueError, RuntimeError, sqlite3.Error)


@dataclass(frozen=True)
class ChunkSettings:
    max_chars: int
    overlap_chars: int
    ocr_threshold: float
    min_text_chars: int = DEFAULT_MIN_TEXT_CHARS


@dataclass
class ChunkSummary:
    documents_processed: int = 0
    documents_changed: int = 0
    chunks_stored: int = 0
    errors: list[tuple[str, str]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Counts and failed file names, for the run log. No document content."""
        return {
            "documents_processed": self.documents_processed,
            "documents_changed": self.documents_changed,
            "chunks_stored": self.chunks_stored,
            "files_failed": [title for title, _ in self.errors],
        }


def extract_text(
    candidate: Candidate,
    path: Path,
    engine: OcrEngine,
    cache: OcrCache,
    settings: ChunkSettings,
) -> DocumentText:
    """Extract a document, with OCR for image-only pages, as canonical text."""
    if candidate.mime_type == PDF_MIME_TYPE:
        return from_pdf(
            PdfExtractor(
                path,
                settings.min_text_chars,
                source_sha256=candidate.sha256,
                engine=engine,
                cache=cache,
                fallback_threshold=settings.ocr_threshold,
            ).extract()
        )
    if candidate.mime_type == DOCX_MIME_TYPE:
        return from_docx(DocxExtractor(path).extract())
    if candidate.mime_type.startswith(IMAGE_MIME_PREFIX):
        return from_image(
            ImageExtractor(
                path,
                source_sha256=candidate.sha256,
                engine=engine,
                cache=cache,
                fallback_threshold=settings.ocr_threshold,
                min_text_chars=settings.min_text_chars,
            ).extract()
        )
    raise ValueError(f"no extractor for MIME type {candidate.mime_type!r}")


def chunk_candidate(
    conn: sqlite3.Connection,
    candidate: Candidate,
    path: Path,
    engine: OcrEngine,
    cache: OcrCache,
    settings: ChunkSettings,
) -> ChunkUpdate:
    """Extract, chunk, and store one document."""
    doc = extract_text(candidate, path, engine, cache, settings)
    chunks = chunk_document(doc, detect_structure(doc), settings.max_chars, settings.overlap_chars)
    return replace_chunks(conn, candidate.document_id, chunks, CHUNK_METHOD)


def chunk_documents(
    conn: sqlite3.Connection,
    engine: OcrEngine,
    cache: OcrCache,
    settings: ChunkSettings,
) -> ChunkSummary:
    """Chunk every candidate document. Per-document failures are recorded."""
    summary = ChunkSummary()
    candidates = list_candidates(conn, CHUNKABLE_MIME_TYPES)
    for position, candidate in enumerate(candidates, start=1):
        log.info("chunk %d of %d: %s", position, len(candidates), candidate.title)
        try:
            path = find_original(conn, candidate)
            if path is None:
                raise FileNotFoundError("no copy matching the registered hash was found")
            update = chunk_candidate(conn, candidate, path, engine, cache, settings)
        except EXPECTED_ERRORS as exc:
            log.error("failed to chunk %s: %s", candidate.title, exc)
            summary.errors.append((candidate.title, str(exc)))
            continue

        summary.documents_processed += 1
        summary.chunks_stored += update.stored
        if update.replaced:
            summary.documents_changed += 1
    return summary
