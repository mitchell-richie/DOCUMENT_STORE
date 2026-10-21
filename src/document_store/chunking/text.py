"""Canonical document text: one string per document, with offsets.

Every extractor produces a different shape (pages, blocks, an OCR page).
The chunker works on one representation: the canonical text, a single string
rebuilt deterministically from the extraction, and a sequence of segments
that map ranges of it back to pages or blocks. Chunk character offsets index
into the canonical text, so a chunk's text is always
canonical[char_start:char_end], and the interface can rebuild the same
string from the original to highlight a passage.

Canonical text by format:

| Format | Canonical text | Segment |
|--------|----------------|---------|
| PDF | Page texts joined with a form feed (one character, so page-relative offsets are canonical offset minus the page's char_start) | One per page |
| DOCX | Block texts joined with a blank line | One per block |
| Image | The OCR text | One page |

A PDF page with no usable text layer takes its OCR text, where available,
and records the OCR confidence.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from document_store.extract.blocks import Heading, TableRow
from document_store.extract.docx import DocxExtraction
from document_store.extract.image import ImageExtraction
from document_store.extract.pdf import PdfExtraction

SegmentKind = Literal["page", "heading", "paragraph", "table_row"]

PAGE_SEPARATOR = "\f"
BLOCK_SEPARATOR = "\n\n"


@dataclass(frozen=True)
class Segment:
    """A contiguous range of the canonical text with its source position."""

    kind: SegmentKind
    char_start: int
    char_end: int
    page: int | None = None  # 1-based; None where the format has no pages
    level: int | None = None  # heading level, for headings only
    ocr_confidence: float | None = None  # set where the text came from OCR


@dataclass(frozen=True)
class DocumentText:
    text: str
    segments: tuple[Segment, ...]

    def segment_text(self, segment: Segment) -> str:
        return self.text[segment.char_start : segment.char_end]


def from_pdf(extraction: PdfExtraction) -> DocumentText:
    """Canonical text for a PDF: page texts joined with form feeds."""
    ocr_by_page = {page.page_number: page for page in extraction.ocr_pages}
    parts: list[str] = []
    segments: list[Segment] = []
    offset = 0
    for page in extraction.pages:
        ocr = None if page.has_text_layer else ocr_by_page.get(page.page_number)
        text = ocr.text if ocr is not None else page.text
        if parts:
            offset += len(PAGE_SEPARATOR)
        segments.append(
            Segment(
                kind="page",
                char_start=offset,
                char_end=offset + len(text),
                page=page.page_number,
                ocr_confidence=ocr.mean_confidence if ocr is not None else None,
            )
        )
        parts.append(text)
        offset += len(text)
    return DocumentText(text=PAGE_SEPARATOR.join(parts), segments=tuple(segments))


def from_docx(extraction: DocxExtraction) -> DocumentText:
    """Canonical text for a Word document: blocks joined with blank lines."""
    parts: list[str] = []
    segments: list[Segment] = []
    offset = 0
    for block in extraction.blocks:
        if parts:
            offset += len(BLOCK_SEPARATOR)
        if isinstance(block, Heading):
            kind: SegmentKind = "heading"
            level: int | None = block.level
        elif isinstance(block, TableRow):
            kind, level = "table_row", None
        else:
            kind, level = "paragraph", None
        segments.append(
            Segment(kind=kind, char_start=offset, char_end=offset + len(block.text), level=level)
        )
        parts.append(block.text)
        offset += len(block.text)
    return DocumentText(text=BLOCK_SEPARATOR.join(parts), segments=tuple(segments))


def from_image(extraction: ImageExtraction) -> DocumentText:
    """Canonical text for an image: its OCR text as page 1."""
    text = extraction.page.text
    segment = Segment(
        kind="page",
        char_start=0,
        char_end=len(text),
        page=1,
        ocr_confidence=extraction.page.mean_confidence,
    )
    return DocumentText(text=text, segments=(segment,))
