"""Structure-aware chunker (STORY-4.2).

Builds chunks from the structure map:

1. Consecutive units are packed into one chunk until adding the next unit
   would exceed ``max_chars``. A heading always starts a new chunk, so a
   heading is kept with the text it introduces.
2. A unit longer than ``max_chars`` is split at sentence boundaries into
   windows of at most ``max_chars``. Each window after the first begins with
   the trailing sentences of the previous window that fit in
   ``overlap_chars``. Windows are chunks of their own; they are never packed
   with neighbouring units.
3. A single sentence longer than ``max_chars`` stays whole.

Every chunk's text is canonical[char_start:char_end]. The algorithm is a
pure function of its inputs, so the same document and settings produce the
same chunks.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from document_store.chunking.structure import Unit, is_paragraph_marker
from document_store.chunking.text import DocumentText

# Bump when the chunking rules change, so re-chunking can tell old output
# from new. Recorded as chunk.chunk_method.
CHUNK_METHOD = "structure-v1"

_SENTENCE_BOUNDARY = re.compile(r"(?<=[.!?])\s+")
# A sentence ending in one of these is joined to the next: the full stop is
# part of an abbreviation, not a sentence end.
_ABBREVIATIONS = re.compile(
    r"\b(?:Mr|Mrs|Ms|Dr|Prof|Hon|St|No|Nos|para|paras|cl|s|ss|r|rr|p|pp|"
    r"Ltd|Inc|Co|Pty|plc|cf|e\.g|i\.e|etc|v|vs)\.$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Chunk:
    ordinal: int  # 0-based, contiguous within the document
    text: str
    char_start: int
    char_end: int
    page_start: int | None
    page_end: int | None
    ocr_confidence: float | None  # lowest confidence of any OCR page the chunk draws on


@dataclass(frozen=True)
class _Piece:
    """A candidate for packing: a whole unit, or one window of a split unit."""

    char_start: int
    char_end: int
    page: int | None
    ocr_confidence: float | None
    starts_chunk: bool  # a heading, or a window of a split unit
    ends_chunk: bool  # a window of a split unit


def _joins_next(fragment: str) -> bool:
    """True if a fragment is not a whole sentence: a paragraph marker, or
    text ending in an abbreviation."""
    return is_paragraph_marker(fragment) or bool(_ABBREVIATIONS.search(fragment))


def _sentence_spans(text: str, base: int) -> list[tuple[int, int]]:
    """Return [start, end) offsets of sentences in text, shifted by base."""
    spans: list[tuple[int, int]] = []
    start = 0
    pending: int | None = None  # start of a fragment waiting to be joined
    for match in _SENTENCE_BOUNDARY.finditer(text):
        fragment_start = pending if pending is not None else start
        if _joins_next(text[fragment_start : match.start()]):
            pending = fragment_start
        else:
            spans.append((base + fragment_start, base + match.start()))
            pending = None
        start = match.end()
    if start < len(text) or pending is not None:
        spans.append((base + (pending if pending is not None else start), base + len(text)))
    return spans


def split_unit(unit: Unit, doc: DocumentText, max_chars: int, overlap_chars: int) -> list[_Piece]:
    """Split an oversized unit into sentence windows with overlap."""
    sentences = _sentence_spans(doc.text[unit.char_start : unit.char_end], unit.char_start)
    pieces: list[_Piece] = []
    first = 0
    while first < len(sentences):
        # Extend the window sentence by sentence while it fits. The first
        # sentence is always taken, even if it alone exceeds the limit.
        last = first
        while (
            last + 1 < len(sentences)
            and sentences[last + 1][1] - sentences[first][0] <= max_chars
        ):
            last += 1
        pieces.append(
            _Piece(
                char_start=sentences[first][0],
                char_end=sentences[last][1],
                page=unit.page,
                ocr_confidence=unit.ocr_confidence,
                starts_chunk=True,
                ends_chunk=True,
            )
        )
        if last + 1 >= len(sentences):
            break
        # Overlap: back up over trailing sentences that fit in overlap_chars,
        # but always advance past the previous window's first sentence.
        next_first = last + 1
        while (
            next_first - 1 > first
            and sentences[last][1] - sentences[next_first - 1][0] <= overlap_chars
        ):
            next_first -= 1
        first = next_first
    return pieces


def _pieces(
    units: tuple[Unit, ...], doc: DocumentText, max_chars: int, overlap_chars: int
) -> list[_Piece]:
    pieces: list[_Piece] = []
    for unit in units:
        if unit.char_end - unit.char_start > max_chars:
            pieces.extend(split_unit(unit, doc, max_chars, overlap_chars))
        else:
            pieces.append(
                _Piece(
                    char_start=unit.char_start,
                    char_end=unit.char_end,
                    page=unit.page,
                    ocr_confidence=unit.ocr_confidence,
                    starts_chunk=unit.kind == "heading",
                    ends_chunk=False,
                )
            )
    return pieces


def _min_confidence(pieces: list[_Piece]) -> float | None:
    values = [p.ocr_confidence for p in pieces if p.ocr_confidence is not None]
    return min(values) if values else None


def _chunk(ordinal: int, group: list[_Piece], doc: DocumentText) -> Chunk:
    start, end = group[0].char_start, group[-1].char_end
    return Chunk(
        ordinal=ordinal,
        text=doc.text[start:end],
        char_start=start,
        char_end=end,
        page_start=group[0].page,
        page_end=group[-1].page,
        ocr_confidence=_min_confidence(group),
    )


def chunk_document(
    doc: DocumentText,
    units: tuple[Unit, ...],
    max_chars: int,
    overlap_chars: int,
) -> tuple[Chunk, ...]:
    """Chunk a document from its structure map.

    Raises:
        ValueError: if max_chars is not positive, or overlap_chars is negative
            or not smaller than max_chars.
    """
    if max_chars < 1:
        raise ValueError("max_chars must be positive")
    if overlap_chars < 0 or overlap_chars >= max_chars:
        raise ValueError("overlap_chars must be between 0 and max_chars - 1")

    chunks: list[Chunk] = []
    group: list[_Piece] = []
    for piece in _pieces(units, doc, max_chars, overlap_chars):
        if group and (
            piece.starts_chunk
            or group[-1].ends_chunk
            or piece.char_end - group[0].char_start > max_chars
        ):
            chunks.append(_chunk(len(chunks), group, doc))
            group = []
        group.append(piece)
    if group:
        chunks.append(_chunk(len(chunks), group, doc))
    return tuple(chunks)
