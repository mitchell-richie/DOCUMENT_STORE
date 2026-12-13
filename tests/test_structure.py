"""Tests for structure detection (STORY-4.1)."""

from pathlib import Path

import pytest

from document_store.chunking.structure import (
    Unit,
    detect_structure,
    is_heading_line,
    is_paragraph_marker,
    paragraph_number,
)
from document_store.chunking.text import DocumentText, Segment, from_docx, from_pdf
from document_store.extract.docx import extract_docx
from document_store.extract.pdf import extract_pdf


def _page_doc(text: str, page: int = 1) -> DocumentText:
    return DocumentText(text=text, segments=(Segment("page", 0, len(text), page=page),))


def _texts(doc: DocumentText, units: tuple[Unit, ...]) -> list[str]:
    return [doc.text[u.char_start : u.char_end] for u in units]


@pytest.mark.parametrize(
    ("line", "number"),
    [
        ("1. The parties agreed.", "1"),
        ("12) Twelve.", "12"),
        ("1.2 Sub-paragraph.", "1.2"),
        ("1.2.3. Deeper.", "1.2.3"),
        ("(3) Bracketed.", "3"),
        ("[4] Square.", "4"),
        ("(a) Lettered.", "a"),
        ("(iv) Roman.", "iv"),
        ("3 May 2024 was the date.", None),
        ("Plain prose.", None),
        ("1.The marker needs a space.", None),
    ],
)
def test_paragraph_number(line: str, number: str | None) -> None:
    assert paragraph_number(line) == number


def test_is_paragraph_marker() -> None:
    assert is_paragraph_marker("1.")
    assert is_paragraph_marker("(a)")
    assert not is_paragraph_marker("1. Text")
    assert not is_paragraph_marker("Text.")


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("PARTICULARS OF CLAIM", True),
        ("SCHEDULE 1", True),
        ("Particulars of Claim", False),
        ("A", False),  # too short to be a title
        ("1. THE PARTIES", False),  # a numbered paragraph, not a heading
        ("X" * 101, False),
    ],
)
def test_is_heading_line(line: str, expected: bool) -> None:
    assert is_heading_line(line) is expected


def test_numbered_paragraphs_in_page_text_yield_numbers() -> None:
    doc = _page_doc(
        "1. The first paragraph\ncontinues on a second line.\n"
        "2. The second paragraph.\n2.1 A sub-paragraph.\n"
    )
    units = detect_structure(doc)

    assert [u.number for u in units] == ["1", "2", "2.1"]
    assert _texts(doc, units) == [
        "1. The first paragraph\ncontinues on a second line.",
        "2. The second paragraph.",
        "2.1 A sub-paragraph.",
    ]
    assert all(u.kind == "paragraph" and u.page == 1 for u in units)


def test_blank_lines_and_headings_split_units() -> None:
    doc = _page_doc("INTRODUCTION\nSome prose.\n\nMore prose\nafter a gap.\n")
    units = detect_structure(doc)

    assert [(u.kind, u.level) for u in units] == [
        ("heading", 1), ("paragraph", None), ("paragraph", None)
    ]
    assert _texts(doc, units) == ["INTRODUCTION", "Some prose.", "More prose\nafter a gap."]


def test_units_never_span_pages(fixtures_dir: Path) -> None:
    doc = from_pdf(extract_pdf(fixtures_dir / "native.pdf"))
    units = detect_structure(doc)

    assert [u.page for u in units] == [1, 1, 2, 2]
    assert [u.number for u in units] == [None, "1", None, "1"]


def test_docx_fixture_yields_heading_hierarchy_and_numbers(fixtures_dir: Path) -> None:
    doc = from_docx(extract_docx(fixtures_dir / "sample.docx"))
    units = detect_structure(doc)

    assert [(u.kind, u.level, u.number) for u in units] == [
        ("heading", 1, None),
        ("paragraph", None, "1"),
        ("paragraph", None, "2"),
        ("table_row", None, None),
        ("table_row", None, None),
    ]


def test_ocr_confidence_is_carried_onto_units() -> None:
    text = "Smudged words.\n"
    doc = DocumentText(
        text=text, segments=(Segment("page", 0, len(text), page=3, ocr_confidence=0.3),)
    )
    (unit,) = detect_structure(doc)
    assert unit.ocr_confidence == 0.3
    assert unit.page == 3


def test_empty_page_yields_no_units() -> None:
    assert detect_structure(_page_doc("\n  \n")) == ()
