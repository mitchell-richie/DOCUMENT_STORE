"""Structure detection (STORY-4.1).

Turns canonical text into a structure map: an ordered sequence of units
(headings, numbered paragraphs, plain paragraphs, table rows), each with its
page and character range. The chunker splits at these units.

Detection is rule-based and deterministic:

- Word headings come from the extractor (style-based), with their level.
- In page text, a short line in capitals with no lowercase letters is a
  heading (level 1). Legal documents commonly set section titles this way.
- A line beginning with a paragraph marker starts a numbered paragraph:
  ``1.``  ``12)``  ``1.2``  ``1.2.3``  ``(3)``  ``[4]``  ``(a)``  ``(iv)``
- A blank line or a page break ends the current unit.
- Anything else continues the current unit.

A unit never spans pages or blocks, and its text is the canonical text
between its offsets with surrounding whitespace trimmed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from document_store.chunking.text import DocumentText, Segment

UnitKind = Literal["heading", "paragraph", "table_row"]

MAX_HEADING_CHARS = 100

# Paragraph markers at the start of a line. Single numbers need a dot or
# bracket ("3." or "3)"), so a date such as "3 May" is not a marker.
# Multi-level numbers ("1.2", "1.2.3") may stand alone.
_MARKER = re.compile(
    r"""^\s*(?:
        (?P<multi>\d+(?:\.\d+)+)\.?            # 1.2  1.2.3  1.2.
      | \(?(?P<single>\d+)[.)]                 # 1.  12)  (3)
      | \[(?P<bracket>\d+)\]                   # [4]
      | \((?P<letter>[a-z]|[ivxlc]+)\)         # (a)  (iv)
    )(?=\s)""",
    re.VERBOSE,
)
_HAS_LETTER = re.compile(r"[A-Za-z]")
_HAS_LOWER = re.compile(r"[a-z]")


@dataclass(frozen=True)
class Unit:
    kind: UnitKind
    char_start: int
    char_end: int
    page: int | None = None
    number: str | None = None  # paragraph number as written, e.g. "1", "1.2", "a"
    level: int | None = None  # heading level
    ocr_confidence: float | None = None


def paragraph_number(line: str) -> str | None:
    """Return the paragraph number a line starts with, or None."""
    match = _MARKER.match(line)
    if match is None:
        return None
    return next(value for value in match.groupdict().values() if value is not None)


def is_paragraph_marker(text: str) -> bool:
    """True if text is nothing but a paragraph marker, such as "1." or "(a")."""
    match = _MARKER.match(text.strip() + " ")
    return match is not None and match.end() == len(text.strip())


def is_heading_line(line: str) -> bool:
    """True for a short line in capitals: at least two letters, none lowercase."""
    stripped = line.strip()
    if not stripped or len(stripped) > MAX_HEADING_CHARS:
        return False
    if paragraph_number(stripped) is not None:
        return False
    return len(_HAS_LETTER.findall(stripped)) >= 2 and _HAS_LOWER.search(stripped) is None


def _trimmed_range(text: str, start: int, end: int) -> tuple[int, int] | None:
    """Narrow [start, end) to exclude surrounding whitespace; None if empty."""
    while start < end and text[start].isspace():
        start += 1
    while end > start and text[end - 1].isspace():
        end -= 1
    return (start, end) if start < end else None


def _page_units(doc: DocumentText, segment: Segment) -> list[Unit]:
    """Split one page of text into units, line by line."""
    units: list[Unit] = []
    current_start: int | None = None
    current_kind: UnitKind = "paragraph"
    current_number: str | None = None

    def close(end: int) -> None:
        nonlocal current_start
        if current_start is None:
            return
        trimmed = _trimmed_range(doc.text, current_start, end)
        if trimmed is not None:
            units.append(
                Unit(
                    kind=current_kind,
                    char_start=trimmed[0],
                    char_end=trimmed[1],
                    page=segment.page,
                    number=current_number,
                    ocr_confidence=segment.ocr_confidence,
                    level=1 if current_kind == "heading" else None,
                )
            )
        current_start = None

    position = segment.char_start
    for line in doc.segment_text(segment).splitlines(keepends=True):
        line_end = position + len(line)
        if not line.strip():
            close(position)
        elif is_heading_line(line):
            close(position)
            current_start, current_kind, current_number = position, "heading", None
            close(line_end)
        else:
            number = paragraph_number(line)
            if number is not None or current_start is None:
                close(position)
                current_start, current_kind, current_number = position, "paragraph", number
        position = line_end
    close(segment.char_end)
    return units


def _block_unit(doc: DocumentText, segment: Segment) -> Unit | None:
    trimmed = _trimmed_range(doc.text, segment.char_start, segment.char_end)
    if trimmed is None:
        return None
    kind: UnitKind = "heading" if segment.kind == "heading" else (
        "table_row" if segment.kind == "table_row" else "paragraph"
    )
    number = (
        paragraph_number(doc.text[trimmed[0] : trimmed[1]]) if kind == "paragraph" else None
    )
    return Unit(
        kind=kind,
        char_start=trimmed[0],
        char_end=trimmed[1],
        page=segment.page,
        number=number,
        level=segment.level,
        ocr_confidence=segment.ocr_confidence,
    )


def detect_structure(doc: DocumentText) -> tuple[Unit, ...]:
    """Return the structure map for a document, in document order."""
    units: list[Unit] = []
    for segment in doc.segments:
        if segment.kind == "page":
            units.extend(_page_units(doc, segment))
        else:
            unit = _block_unit(doc, segment)
            if unit is not None:
                units.append(unit)
    return tuple(units)
