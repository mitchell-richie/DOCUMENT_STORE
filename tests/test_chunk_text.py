"""Tests for canonical document text (STORY-4.1, STORY-4.3)."""

from pathlib import Path

from document_store.chunking.text import PAGE_SEPARATOR, from_docx, from_image, from_pdf
from document_store.extract.docx import extract_docx
from document_store.extract.image import ImageExtraction
from document_store.extract.ocr import OcrPage
from document_store.extract.pdf import PageText, PdfExtraction, extract_pdf


def test_pdf_pages_are_joined_with_form_feed_and_offsets_match(fixtures_dir: Path) -> None:
    extraction = extract_pdf(fixtures_dir / "native.pdf")
    doc = from_pdf(extraction)

    assert doc.text.count(PAGE_SEPARATOR) == 1
    assert [s.page for s in doc.segments] == [1, 2]
    for segment, page in zip(doc.segments, extraction.pages, strict=True):
        assert doc.segment_text(segment) == page.text
        assert segment.ocr_confidence is None


def test_pdf_page_without_text_layer_takes_ocr_text() -> None:
    extraction = PdfExtraction(
        pages=(
            PageText(1, "Native text on page one.", True, False),
            PageText(2, "", False, True),
        ),
        ocr_pages=(OcrPage(2, "Recognised text.", 0.42),),
    )
    doc = from_pdf(extraction)

    assert doc.text == "Native text on page one.\fRecognised text."
    assert doc.segment_text(doc.segments[1]) == "Recognised text."
    assert doc.segments[1].ocr_confidence == 0.42


def test_docx_blocks_keep_kind_and_level(fixtures_dir: Path) -> None:
    extraction = extract_docx(fixtures_dir / "sample.docx")
    doc = from_docx(extraction)

    assert [s.kind for s in doc.segments] == [
        "heading", "paragraph", "paragraph", "table_row", "table_row"
    ]
    assert doc.segments[0].level == 1
    assert all(s.page is None for s in doc.segments)
    for segment, block in zip(doc.segments, extraction.blocks, strict=True):
        assert doc.segment_text(segment) == block.text


def test_image_is_a_single_ocr_page() -> None:
    doc = from_image(
        ImageExtraction(OcrPage(1, "Total 12.50", 0.9), needs_vision=False, low_confidence=False)
    )
    assert doc.text == "Total 12.50"
    assert doc.segments[0].page == 1
    assert doc.segments[0].ocr_confidence == 0.9
