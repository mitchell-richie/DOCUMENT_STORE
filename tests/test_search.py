"""Tests for the hybrid search service (STORY-4.7)."""

import sqlite3
from collections.abc import Sequence

import pytest

from conftest import insert_chunk
from document_store.db.vector import ensure_vector_table, insert_embeddings
from document_store.gateway import EmbedResult, GatewayUnavailableError
from document_store.search.service import (
    MODE_HYBRID,
    MODE_KEYWORD,
    MODE_VECTOR,
    RRF_K,
    SearchError,
    VectorSettings,
    fts_query,
    reciprocal_rank_fusion,
    search,
)

MODEL = "bge-m3"
DIMENSIONS = 3
VECTOR = VectorSettings(model=MODEL, dimensions=DIMENSIONS)


class QueryVectors:
    """Embeds each query to a fixed vector; records the queries it saw."""

    def __init__(self, vector: Sequence[float], dimensions: int = DIMENSIONS) -> None:
        self.vector = list(vector)
        self.dimensions = dimensions
        self.queries: list[str] = []

    def embed(self, texts: Sequence[str], model: str) -> EmbedResult:
        self.queries.extend(texts)
        return EmbedResult(
            embeddings=[self.vector[: self.dimensions]], model=model, dimensions=self.dimensions
        )


class Unavailable:
    def embed(self, texts: Sequence[str], model: str) -> EmbedResult:
        raise GatewayUnavailableError("gateway /embed unavailable after 3 attempt(s)")


def _embed(conn: sqlite3.Connection, vectors: dict[int, list[float]]) -> None:
    table = ensure_vector_table(conn, MODEL, DIMENSIONS)
    insert_embeddings(conn, table, list(vectors.items()))
    conn.commit()


def _add_document(conn: sqlite3.Connection, document_id: int, title: str, route: str) -> None:
    conn.execute(
        "INSERT INTO source_file (id, sha256, size_bytes, imported_at) "
        "VALUES (?, ?, 1, '2025-01-01T00:00:00+00:00')",
        (document_id, f"hash-{document_id}"),
    )
    conn.execute(
        "INSERT INTO document (id, source_file_id, title, doc_class, processing_route, created_at) "
        "VALUES (?, ?, ?, 'correspondence', ?, '2025-01-01T00:00:00+00:00')",
        (document_id, document_id, title, route),
    )


def _chunk_in(conn: sqlite3.Connection, document_id: int, text: str, ordinal: int = 0) -> int:
    cursor = conn.execute(
        "INSERT INTO chunk (document_id, ordinal, page_start, page_end, text, char_start, "
        "char_end, chunk_method) VALUES (?, ?, 2, 3, ?, 10, ?, 'test')",
        (document_id, ordinal, text, 10 + len(text)),
    )
    assert cursor.lastrowid is not None
    return cursor.lastrowid


def _ids(results) -> list[int]:
    return [result.chunk_id for result in results]


def _highlighted(result) -> list[str]:
    return [result.snippet.text[start:end] for start, end in result.snippet.highlights]


# -- Query parsing ----------------------------------------------------------


def test_words_and_quoted_phrases_become_fts_strings() -> None:
    assert fts_query('contract "signed in March"') == '"contract" OR "signed in March"'


def test_fts_syntax_in_input_is_matched_as_text() -> None:
    assert fts_query("O'Brien AND NOT smith* -x (a)") == (
        '"O\'Brien" OR "AND" OR "NOT" OR "smith*" OR "-x" OR "(a)"'
    )


def test_input_without_words_has_no_fts_query() -> None:
    assert fts_query('  -- "" ... ') is None


def test_unbalanced_quote_does_not_break_the_query() -> None:
    assert fts_query('"open phrase') == '"open" OR "phrase"'


# -- Keyword mode -----------------------------------------------------------


def test_keyword_mode_needs_no_embedder(conn: sqlite3.Connection) -> None:
    wanted = insert_chunk(conn, "The tenancy agreement was signed in March.", ordinal=0)
    insert_chunk(conn, "Unrelated text about a hearing.", ordinal=1)

    results = search(conn, '"signed in March"', mode=MODE_KEYWORD)

    assert _ids(results) == [wanted]
    assert results[0].keyword_rank == 1
    assert results[0].vector_rank is None


def test_keyword_mode_finds_names_with_punctuation(conn: sqlite3.Connection) -> None:
    wanted = insert_chunk(conn, "Letter from O'Brien dated 3 May.", ordinal=0)
    insert_chunk(conn, "Letter from Brian dated 4 May.", ordinal=1)

    assert _ids(search(conn, '"O\'Brien"', mode=MODE_KEYWORD)) == [wanted]


def test_keyword_ranking_prefers_chunks_matching_more_terms(conn: sqlite3.Connection) -> None:
    one_term = insert_chunk(conn, "The deposit was returned late.", ordinal=0)
    both_terms = insert_chunk(conn, "The deposit was withheld by the landlord.", ordinal=1)

    assert _ids(search(conn, "deposit landlord", mode=MODE_KEYWORD)) == [both_terms, one_term]


def test_query_with_operators_does_not_raise(conn: sqlite3.Connection) -> None:
    insert_chunk(conn, "Section (a) of the order.", ordinal=0)
    assert search(conn, 'NEAR( "x OR * -', mode=MODE_KEYWORD) == []


def test_empty_query_returns_nothing(conn: sqlite3.Connection) -> None:
    insert_chunk(conn, "Some text.")
    assert search(conn, "   ", mode=MODE_KEYWORD) == []


# -- Vector mode ------------------------------------------------------------


def test_vector_mode_orders_by_distance(conn: sqlite3.Connection) -> None:
    far = insert_chunk(conn, "far", ordinal=0)
    near = insert_chunk(conn, "near", ordinal=1)
    middle = insert_chunk(conn, "middle", ordinal=2)
    _embed(conn, {far: [0, 0, 1], near: [1, 0, 0], middle: [1, 1, 0]})
    embedder = QueryVectors([1, 0, 0])

    results = search(conn, "anything", mode=MODE_VECTOR, embedder=embedder, vector=VECTOR)

    assert _ids(results) == [near, middle, far]
    assert [r.vector_rank for r in results] == [1, 2, 3]
    assert all(r.keyword_rank is None for r in results)
    assert embedder.queries == ["anything"]


def test_vector_mode_without_embeddings_is_a_search_error(conn: sqlite3.Connection) -> None:
    insert_chunk(conn, "text")
    with pytest.raises(SearchError, match="run the embedding stage"):
        search(conn, "text", mode=MODE_VECTOR, embedder=QueryVectors([1, 0, 0]), vector=VECTOR)


def test_query_vector_of_wrong_dimension_is_a_search_error(conn: sqlite3.Connection) -> None:
    chunk = insert_chunk(conn, "text")
    _embed(conn, {chunk: [1, 0, 0]})
    with pytest.raises(SearchError, match="2 dimensions"):
        search(
            conn, "text", mode=MODE_VECTOR,
            embedder=QueryVectors([1, 0], dimensions=2), vector=VECTOR,
        )


def test_gateway_failure_propagates(conn: sqlite3.Connection) -> None:
    chunk = insert_chunk(conn, "text")
    _embed(conn, {chunk: [1, 0, 0]})
    with pytest.raises(GatewayUnavailableError):
        search(conn, "text", mode=MODE_HYBRID, embedder=Unavailable(), vector=VECTOR)


@pytest.mark.parametrize("mode", [MODE_HYBRID, MODE_VECTOR])
def test_vector_modes_require_an_embedder(conn: sqlite3.Connection, mode: str) -> None:
    with pytest.raises(ValueError, match="embedder"):
        search(conn, "text", mode=mode)


def test_unknown_mode_is_rejected(conn: sqlite3.Connection) -> None:
    with pytest.raises(ValueError, match="mode"):
        search(conn, "text", mode="fuzzy")


# -- Fusion -----------------------------------------------------------------


def test_rrf_scores_and_ties() -> None:
    fused = reciprocal_rank_fusion([10, 20], [30, 20])

    assert [item.chunk_id for item in fused] == [20, 10, 30]
    assert fused[0].score == pytest.approx(2 / (RRF_K + 2))
    # 10 and 30 are both rank 1 in one list: equal scores, lower ID first.
    assert fused[1].score == fused[2].score == pytest.approx(1 / (RRF_K + 1))
    assert (fused[0].keyword_rank, fused[0].vector_rank) == (2, 2)


def test_hybrid_ranks_agreement_above_a_single_list(conn: sqlite3.Connection) -> None:
    keyword_only = insert_chunk(conn, "The landlord kept the deposit.", ordinal=0)
    both = insert_chunk(conn, "Deposit dispute over the flat.", ordinal=1)
    vector_only = insert_chunk(conn, "Money held back at the end of the lease.", ordinal=2)
    _embed(conn, {both: [1, 1, 0], vector_only: [1, 0, 0]})  # keyword_only has no vector

    results = search(
        conn, "deposit landlord", mode=MODE_HYBRID,
        embedder=QueryVectors([1, 0, 0]), vector=VECTOR,
    )

    assert _ids(results)[0] == both
    assert set(_ids(results)) == {keyword_only, both, vector_only}
    by_id = {r.chunk_id: r for r in results}
    assert by_id[both].keyword_rank is not None and by_id[both].vector_rank is not None
    assert by_id[vector_only].keyword_rank is None


def test_limit_applies_after_fusion(conn: sqlite3.Connection) -> None:
    ids = [insert_chunk(conn, f"deposit note {n}", ordinal=n) for n in range(5)]
    _embed(conn, {chunk_id: [1, 0, n / 10] for n, chunk_id in enumerate(ids)})

    results = search(
        conn, "deposit", mode=MODE_HYBRID, limit=2,
        embedder=QueryVectors([1, 0, 0]), vector=VECTOR,
    )

    assert len(results) == 2


# -- Results ----------------------------------------------------------------


def test_results_carry_source_metadata_and_highlighted_snippet(conn: sqlite3.Connection) -> None:
    _add_document(conn, 7, "Letter to landlord.pdf", "standard")
    text = "We write regarding the deposit for the flat at 12 High Street."
    chunk = _chunk_in(conn, 7, text)
    _embed(conn, {chunk: [1, 0, 0]})

    [result] = search(
        conn, "Deposit", mode=MODE_HYBRID, embedder=QueryVectors([1, 0, 0]), vector=VECTOR
    )

    assert result.chunk_id == chunk
    assert result.document_id == 7
    assert result.document_title == "Letter to landlord.pdf"
    assert result.doc_class == "correspondence"
    assert (result.page_start, result.page_end) == (2, 3)
    assert (result.char_start, result.char_end) == (10, 10 + len(text))
    assert (result.keyword_rank, result.vector_rank) == (1, 1)
    assert _highlighted(result) == ["deposit"]
    assert "" not in result.snippet.text and "" not in result.snippet.text


def test_snippet_highlights_diacritic_folded_matches(conn: sqlite3.Connection) -> None:
    insert_chunk(conn, "Meeting with Señor García on Tuesday.")
    [result] = search(conn, "garcia", mode=MODE_KEYWORD)
    assert _highlighted(result) == ["García"]


def test_vector_only_hit_gets_the_start_of_the_chunk(conn: sqlite3.Connection) -> None:
    text = "Money held back at the end of the lease. " * 10
    chunk = insert_chunk(conn, text)
    _embed(conn, {chunk: [1, 0, 0]})

    [result] = search(
        conn, "deposit", mode=MODE_HYBRID, embedder=QueryVectors([1, 0, 0]), vector=VECTOR
    )

    assert result.snippet.highlights == ()
    assert result.snippet.text.startswith("Money held back")
    assert result.snippet.text.endswith("…")
    assert len(result.snippet.text) <= 201


def test_ocr_confidence_is_reported(conn: sqlite3.Connection) -> None:
    chunk = insert_chunk(conn, "Smudged deposit receipt.")
    conn.execute("UPDATE chunk SET ocr_confidence = 0.42 WHERE id = ?", (chunk,))
    [result] = search(conn, "deposit", mode=MODE_KEYWORD)
    assert result.ocr_confidence == pytest.approx(0.42)


# -- Routes -----------------------------------------------------------------


@pytest.mark.parametrize("route", ["external", "index_only"])
def test_chunks_off_a_content_route_are_never_returned(
    conn: sqlite3.Connection, route: str
) -> None:
    allowed = insert_chunk(conn, "deposit paid", ordinal=0)
    _add_document(conn, 2, "statement.pdf", route)
    hidden = _chunk_in(conn, 2, "deposit paid in full")
    _embed(conn, {allowed: [0, 1, 0], hidden: [1, 0, 0]})
    embedder = QueryVectors([1, 0, 0])

    for mode in (MODE_KEYWORD, MODE_VECTOR, MODE_HYBRID):
        results = search(conn, "deposit", mode=mode, embedder=embedder, vector=VECTOR)
        assert _ids(results) == [allowed], mode


def test_local_only_chunks_are_returned(conn: sqlite3.Connection) -> None:
    _add_document(conn, 3, "order.pdf", "local_only")
    chunk = _chunk_in(conn, 3, "in camera order on the deposit")
    assert _ids(search(conn, "deposit", mode=MODE_KEYWORD)) == [chunk]


# -- End to end -------------------------------------------------------------


def test_fixture_documents_are_searchable_after_chunking_and_embedding(
    conn: sqlite3.Connection, classifier, router, originals, tmp_path
) -> None:
    from conftest import FakeEmbedder, NoEngine
    from document_store.chunking.pipeline import ChunkSettings, chunk_documents
    from document_store.embedding.pipeline import EmbedSettings, EmbedSummary, embed_chunks
    from document_store.extract.ocr import OcrCache
    from document_store.ingest.pipeline import ingest_folder

    ingest_folder(conn, classifier, router, originals, originals)
    chunk_documents(
        conn, NoEngine(), OcrCache(tmp_path / "cache"),
        ChunkSettings(max_chars=2000, overlap_chars=200, ocr_threshold=0.6),
    )
    embedder = FakeEmbedder(DIMENSIONS)
    embed_chunks(conn, embedder, EmbedSettings(MODEL, DIMENSIONS, batch_size=8), EmbedSummary())

    results = search(
        conn, '"second numbered paragraph"', mode=MODE_HYBRID, embedder=embedder, vector=VECTOR
    )

    top = results[0]
    assert top.document_title == "letter.docx"
    assert top.doc_class == "correspondence"
    assert top.keyword_rank == 1 and top.vector_rank is not None
    assert _highlighted(top) == ["second numbered paragraph"]
    chunk_text = conn.execute("SELECT text FROM chunk WHERE id = ?", (top.chunk_id,)).fetchone()
    assert "second numbered paragraph" in chunk_text["text"]
    # Every fixture chunk has a vector, so vector search contributes all of them.
    assert len(results) == conn.execute("SELECT COUNT(*) FROM chunk").fetchone()[0]
