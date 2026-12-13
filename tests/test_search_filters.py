"""Tests for search filters (STORY-4.8)."""

import sqlite3
from collections.abc import Sequence

import pytest

from document_store.db.vector import ensure_vector_table, insert_embeddings
from document_store.gateway import EmbedResult
from document_store.search.service import (
    MODE_HYBRID,
    MODE_KEYWORD,
    MODE_VECTOR,
    MODES,
    SearchFilters,
    VectorSettings,
    search,
)

MODEL = "bge-m3"
DIMENSIONS = 3
VECTOR = VectorSettings(model=MODEL, dimensions=DIMENSIONS)
PERSON = 1
COMPANY = 2

# id: (doc_class, route, doc_date, ocr_confidence of its "deposit" chunk)
DOCUMENTS = {
    1: ("correspondence", "standard", "2024-03-10", None),
    2: ("court_filing", "standard", "2024-06-01", 0.9),
    3: ("receipt", "local_only", None, 0.3),
    4: ("correspondence", "standard", "2023-12-31", 0.5),
    5: ("correspondence", "external", "2024-03-10", None),  # never searchable
}

# (document, entity, status): mentions, each in a chunk of its own.
MENTIONS = [
    (1, PERSON, "proposed"),
    (2, PERSON, "confirmed"),
    (2, COMPANY, "edited"),
    (3, PERSON, "rejected"),
    (4, COMPANY, "rejected"),
]


class QueryVectors:
    def embed(self, texts: Sequence[str], model: str) -> EmbedResult:
        return EmbedResult(embeddings=[[1.0, 0.0, 0.0]], model=model, dimensions=DIMENSIONS)


def _insert_chunk(
    conn: sqlite3.Connection, document_id: int, ordinal: int, text: str,
    ocr_confidence: float | None = None,
) -> int:
    cursor = conn.execute(
        "INSERT INTO chunk (document_id, ordinal, text, char_start, char_end, chunk_method, "
        "ocr_confidence) VALUES (?, ?, ?, 0, ?, 'test', ?)",
        (document_id, ordinal, text, len(text), ocr_confidence),
    )
    assert cursor.lastrowid is not None
    return cursor.lastrowid


@pytest.fixture
def corpus(conn: sqlite3.Connection) -> sqlite3.Connection:
    """Five documents, each with one chunk about the deposit, which alone has a vector.

    Entity mentions sit in separate chunks that contain no query term and
    have no vector, so they never appear in results themselves.
    """
    vectors = {}
    for document_id, (doc_class, route, doc_date, confidence) in DOCUMENTS.items():
        conn.execute(
            "INSERT INTO source_file (id, sha256, size_bytes, imported_at) "
            "VALUES (?, ?, 1, '2025-01-01T00:00:00+00:00')",
            (document_id, f"hash-{document_id}"),
        )
        conn.execute(
            "INSERT INTO document (id, source_file_id, title, doc_class, processing_route, "
            "doc_date, doc_date_source, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, '2025-01-01T00:00:00+00:00')",
            (
                document_id, document_id, f"doc {document_id}", doc_class, route, doc_date,
                "manual" if doc_date else None,
            ),
        )
        chunk = _insert_chunk(conn, document_id, 0, "The deposit was withheld.", confidence)
        vectors[chunk] = [1.0, 0.0, document_id / 10]

    for entity_id, name in ((PERSON, "A. Person"), (COMPANY, "Company Ltd")):
        conn.execute(
            "INSERT INTO entity (id, entity_type, canonical_name, created_at) "
            "VALUES (?, 'person', ?, '2025-01-01T00:00:00+00:00')",
            (entity_id, name),
        )
    for ordinal, (document_id, entity_id, status) in enumerate(MENTIONS, start=1):
        chunk = _insert_chunk(conn, document_id, ordinal, "Named in the letter.")
        conn.execute(
            "INSERT INTO entity_mention (entity_id, chunk_id, quote, status, created_at) "
            "VALUES (?, ?, 'Named', ?, '2025-01-01T00:00:00+00:00')",
            (entity_id, chunk, status),
        )

    insert_embeddings(conn, ensure_vector_table(conn, MODEL, DIMENSIONS), list(vectors.items()))
    conn.commit()
    return conn


def _documents(conn: sqlite3.Connection, mode: str, filters: SearchFilters, **kw) -> set[int]:
    results = search(
        conn, "deposit", mode=mode, embedder=QueryVectors(), vector=VECTOR, filters=filters, **kw
    )
    return {result.document_id for result in results}


CASES = {
    "no filters": (SearchFilters(), {1, 2, 3, 4}),
    "date from": (SearchFilters(date_from="2024-01-01"), {1, 2}),
    "date to is inclusive": (SearchFilters(date_to="2024-06-01"), {1, 2, 4}),
    "date range": (SearchFilters(date_from="2024-01-01", date_to="2024-03-31"), {1}),
    "single day": (SearchFilters(date_from="2023-12-31", date_to="2023-12-31"), {4}),
    "date range with undated": (
        SearchFilters(date_from="2024-01-01", include_undated=True), {1, 2, 3}
    ),
    "one class": (SearchFilters(doc_classes=frozenset({"correspondence"})), {1, 4}),
    "several classes": (
        SearchFilters(doc_classes=frozenset({"correspondence", "receipt"})), {1, 3, 4}
    ),
    "entity, any chunk of the document, rejected ignored": (
        SearchFilters(entity_ids=frozenset({PERSON})), {1, 2}
    ),
    "several entities must all be mentioned": (
        SearchFilters(entity_ids=frozenset({PERSON, COMPANY})), {2}
    ),
    "OCR confidence, inclusive, no-OCR chunks pass": (
        SearchFilters(min_ocr_confidence=0.5), {1, 2, 4}
    ),
    "class and date": (
        SearchFilters(doc_classes=frozenset({"correspondence"}), date_from="2024-01-01"), {1}
    ),
    "entity, OCR confidence, and date": (
        SearchFilters(entity_ids=frozenset({PERSON}), min_ocr_confidence=0.95,
                      date_to="2024-12-31"),
        {1},
    ),
    "class and undated": (
        SearchFilters(doc_classes=frozenset({"receipt"}), date_to="2024-12-31",
                      include_undated=True),
        {3},
    ),
    "class and OCR confidence exclude everything": (
        SearchFilters(doc_classes=frozenset({"receipt"}), min_ocr_confidence=0.5), set()
    ),
}


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("filters, expected", CASES.values(), ids=CASES.keys())
def test_filters_narrow_results_in_every_mode(
    corpus: sqlite3.Connection, mode: str, filters: SearchFilters, expected: set[int]
) -> None:
    assert _documents(corpus, mode, filters) == expected


def test_vector_filter_applies_before_the_neighbour_search(corpus: sqlite3.Connection) -> None:
    # Document 4's chunk is the farthest from the query; with one candidate,
    # filtering after the search would leave nothing.
    filters = SearchFilters(date_to="2023-12-31")
    assert _documents(corpus, MODE_VECTOR, filters, candidates=1, limit=1) == {4}


def test_keyword_filter_applies_before_ranking(corpus: sqlite3.Connection) -> None:
    corpus.execute("UPDATE chunk SET text = 'deposit deposit deposit' WHERE document_id = 1")
    filters = SearchFilters(doc_classes=frozenset({"court_filing"}))
    assert _documents(corpus, MODE_KEYWORD, filters, candidates=1, limit=1) == {2}


def test_hybrid_returns_full_limit_under_a_filter(corpus: sqlite3.Connection) -> None:
    filters = SearchFilters(doc_classes=frozenset({"correspondence"}))
    assert _documents(corpus, MODE_HYBRID, filters, candidates=2, limit=2) == {1, 4}


@pytest.mark.parametrize(
    "kwargs, message",
    [
        ({"date_from": "10/03/2024"}, "YYYY-MM-DD"),
        ({"date_to": "20240310"}, "YYYY-MM-DD"),
        ({"date_from": "2024-02-30"}, "YYYY-MM-DD"),
        ({"date_from": "2024-05-01", "date_to": "2024-04-01"}, "after"),
        ({"doc_classes": frozenset({"letter"})}, "unknown doc_class: letter"),
        ({"min_ocr_confidence": 1.5}, "between 0 and 1"),
    ],
)
def test_invalid_filters_are_rejected(kwargs: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        SearchFilters(**kwargs)
