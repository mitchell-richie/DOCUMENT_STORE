"""Tests for the structure-aware chunker (STORY-4.2)."""

from itertools import pairwise
from pathlib import Path

import pytest

from document_store.chunking.chunker import Chunk, _sentence_spans, chunk_document
from document_store.chunking.structure import detect_structure
from document_store.chunking.text import DocumentText, Segment, from_pdf
from document_store.extract.pdf import extract_pdf


def _page_doc(*pages: str) -> DocumentText:
    text = "\f".join(pages)
    segments = []
    offset = 0
    for number, page in enumerate(pages, start=1):
        segments.append(Segment("page", offset, offset + len(page), page=number))
        offset += len(page) + 1
    return DocumentText(text=text, segments=tuple(segments))


def _chunks(doc: DocumentText, max_chars: int, overlap: int = 0) -> tuple[Chunk, ...]:
    return chunk_document(doc, detect_structure(doc), max_chars, overlap)


def _assert_offsets_match(doc: DocumentText, chunks: tuple[Chunk, ...]) -> None:
    for chunk in chunks:
        assert doc.text[chunk.char_start : chunk.char_end] == chunk.text
    assert [c.ordinal for c in chunks] == list(range(len(chunks)))


def test_sentences_respect_markers_and_abbreviations() -> None:
    text = "1. Mr. Smith met No. 4. He left (see para. 3). Done! Next"
    assert [text[a:b] for a, b in _sentence_spans(text, 0)] == [
        "1. Mr. Smith met No. 4.", "He left (see para. 3).", "Done!", "Next"
    ]


def test_small_units_pack_into_one_chunk() -> None:
    doc = _page_doc("1. First.\n2. Second.\n3. Third.\n")
    (chunk,) = _chunks(doc, max_chars=2000)

    assert chunk.text == "1. First.\n2. Second.\n3. Third."
    assert (chunk.page_start, chunk.page_end) == (1, 1)
    _assert_offsets_match(doc, (chunk,))


def test_packing_stops_at_size_limit() -> None:
    doc = _page_doc("1. First.\n2. Second.\n3. Third.\n")
    chunks = _chunks(doc, max_chars=22)

    assert [c.text for c in chunks] == ["1. First.\n2. Second.", "3. Third."]
    _assert_offsets_match(doc, chunks)


def test_heading_starts_a_new_chunk_and_stays_with_its_text() -> None:
    doc = _page_doc("Intro prose.\nPART ONE\nFirst part.\nPART TWO\nSecond part.\n")
    chunks = _chunks(doc, max_chars=2000)

    assert [c.text for c in chunks] == [
        "Intro prose.", "PART ONE\nFirst part.", "PART TWO\nSecond part."
    ]


def test_chunk_spanning_pages_records_page_range() -> None:
    doc = _page_doc("Page one text.\n", "Page two text.\n")
    (chunk,) = _chunks(doc, max_chars=2000)

    assert (chunk.page_start, chunk.page_end) == (1, 2)
    assert chunk.text == "Page one text.\n\fPage two text."
    _assert_offsets_match(doc, (chunk,))


def test_oversized_unit_is_split_at_sentences_with_overlap() -> None:
    sentences = [f"Sentence number {n} is here." for n in range(1, 7)]
    doc = _page_doc(" ".join(sentences) + "\n")
    chunks = _chunks(doc, max_chars=60, overlap=30)

    assert len(chunks) > 1
    _assert_offsets_match(doc, chunks)
    for chunk in chunks:
        assert len(chunk.text) <= 60
        assert chunk.text.startswith("Sentence")
        assert chunk.text.endswith("here.")
    # Each window after the first repeats the previous window's last sentence.
    for previous, current in pairwise(chunks):
        assert current.char_start < previous.char_end
        assert current.text.startswith(previous.text.rsplit(". ", 1)[-1][:20])
    # The whole unit is covered.
    assert chunks[0].char_start == 0
    assert chunks[-1].char_end == len(doc.text.rstrip())


def test_split_windows_are_not_packed_with_neighbours() -> None:
    long_unit = "A long one. " * 10
    doc = _page_doc(f"Short before.\n\n{long_unit.strip()}\n\nShort after.\n")
    chunks = _chunks(doc, max_chars=50, overlap=0)

    assert chunks[0].text == "Short before."
    assert chunks[-1].text == "Short after."
    assert all(len(c.text) <= 50 for c in chunks)
    _assert_offsets_match(doc, chunks)


def test_single_sentence_longer_than_limit_stays_whole() -> None:
    sentence = "word " * 40
    doc = _page_doc(sentence.strip() + "\n")
    (chunk,) = _chunks(doc, max_chars=50)

    assert chunk.text == sentence.strip()


def test_no_chunk_exceeds_limit_except_single_sentences() -> None:
    doc = _page_doc(
        "1. Short.\n2. " + "Another sentence. " * 20 + "\n3. " + "x" * 120 + "\n"
    )
    chunks = _chunks(doc, max_chars=100, overlap=20)

    for chunk in chunks:
        assert len(chunk.text) <= 100 or len(_sentence_spans(chunk.text, 0)) == 1
    _assert_offsets_match(doc, chunks)


def test_ocr_confidence_is_the_lowest_page_confidence() -> None:
    text = "Page one.\fPage two."
    doc = DocumentText(
        text=text,
        segments=(
            Segment("page", 0, 9, page=1, ocr_confidence=0.8),
            Segment("page", 10, 19, page=2, ocr_confidence=0.4),
        ),
    )
    (chunk,) = _chunks(doc, max_chars=2000)
    assert chunk.ocr_confidence == 0.4


def test_chunking_is_deterministic(fixtures_dir: Path) -> None:
    path = fixtures_dir / "native.pdf"
    first = _chunks(from_pdf(extract_pdf(path)), 40, 10)
    second = _chunks(from_pdf(extract_pdf(path)), 40, 10)
    assert first == second


def test_empty_document_yields_no_chunks() -> None:
    assert _chunks(_page_doc(""), max_chars=100) == ()


@pytest.mark.parametrize(("max_chars", "overlap"), [(0, 0), (10, 10), (10, -1), (10, 11)])
def test_invalid_settings_are_rejected(max_chars: int, overlap: int) -> None:
    with pytest.raises(ValueError):
        chunk_document(_page_doc("x"), (), max_chars, overlap)
