"""Hybrid search over stored chunks (STORY-4.7).

Two retrievers each return a ranked candidate list:

- keyword: FTS5 BM25 over chunk_fts
- vector: sqlite-vec nearest neighbours in the active model's table, for the
  query embedded through the LLM Gateway

Hybrid mode merges them by reciprocal rank fusion (RRF): a chunk's score is
the sum over the lists it appears in of 1 / (RRF_K + rank). Keyword-only and
vector-only modes return one list, scored the same way, so scores are
comparable across modes.

Filters (STORY-4.8) restrict the chunks both retrievers rank, in SQL,
before ranking: a filtered search ranks only the chunks that pass, so it
returns as many results as an unfiltered one when enough chunks pass. Only
chunks of documents on a content route are ever candidates. A document
leaving a content route has its chunks deleted (STORY-4.11), so this is a
safeguard.

Privacy: query text and chunk text are never logged.
"""

from __future__ import annotations

import logging
import re
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Protocol

from document_store.constants import CONTENT_ROUTES, DOC_CLASSES
from document_store.db.vector import nearest, vector_table_name
from document_store.gateway import EmbedResult

log = logging.getLogger(__name__)

MODE_HYBRID = "hybrid"
MODE_KEYWORD = "keyword"
MODE_VECTOR = "vector"
MODES = (MODE_HYBRID, MODE_KEYWORD, MODE_VECTOR)

# The usual RRF constant (Cormack et al., 2009). Damps the weight of the top
# few ranks so that agreement between lists counts for more than one high rank.
RRF_K = 60

# Snippet highlight markers: private-use characters, which extracted text
# does not contain, so they can be found unambiguously and turned into offsets.
_MARK_OPEN = ""
_MARK_CLOSE = ""
_ELLIPSIS = "…"
SNIPPET_TOKENS = 24
SNIPPET_FALLBACK_CHARS = 200

# A double-quoted phrase, or a run of anything but whitespace and quotes.
_QUERY_PART = re.compile(r'"([^"]*)"|([^\s"]+)')
_WORD = re.compile(r"\w")


class SearchError(Exception):
    """The search could not be run as asked. str() is safe to show and log."""


class QueryEmbedder(Protocol):
    def embed(self, texts: Sequence[str], model: str) -> EmbedResult: ...


@dataclass(frozen=True)
class VectorSettings:
    model: str
    dimensions: int
    # Put before the query when embedding it, for models trained with task
    # prefixes (STORY-4.6). Empty for models without one.
    query_prefix: str = ""


def _is_iso_date(value: str) -> bool:
    """True for a valid YYYY-MM-DD date (fromisoformat alone also accepts 20240501)."""
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return len(value) == 10


@dataclass(frozen=True)
class SearchFilters:
    """Restrictions on which chunks are searched. All given filters apply together.

    date_from, date_to: inclusive bounds on the document date, as ISO dates
        (YYYY-MM-DD). Documents with no date are excluded when either bound
        is set, unless include_undated is true.
    doc_classes: keep documents of any of these classes.
    entity_ids: keep documents that mention every one of these entities in
        some chunk, counting proposed, confirmed, and edited mentions but not
        rejected ones. Every chunk of such a document is kept.
    min_ocr_confidence: keep chunks whose OCR confidence is at least this.
        Chunks with no OCR text (confidence null) always pass.
    """

    date_from: str | None = None
    date_to: str | None = None
    include_undated: bool = False
    doc_classes: frozenset[str] = frozenset()
    entity_ids: frozenset[int] = frozenset()
    min_ocr_confidence: float | None = None

    def __post_init__(self) -> None:
        for name in ("date_from", "date_to"):
            value = getattr(self, name)
            if value is not None and not _is_iso_date(value):
                raise ValueError(f"{name} must be a date as YYYY-MM-DD: {value!r}")
        if self.date_from and self.date_to and self.date_from > self.date_to:
            raise ValueError("date_from is after date_to")
        unknown = set(self.doc_classes) - DOC_CLASSES
        if unknown:
            raise ValueError(f"unknown doc_class: {', '.join(sorted(unknown))}")
        if self.min_ocr_confidence is not None and not 0 <= self.min_ocr_confidence <= 1:
            raise ValueError("min_ocr_confidence must be between 0 and 1")


NO_FILTERS = SearchFilters()


@dataclass(frozen=True)
class Snippet:
    """A passage of the chunk with matched terms marked.

    `highlights` are (start, end) offsets into `text`. `text` is the chunk
    text with leading or trailing parts replaced by an ellipsis; it is not
    itself an offset into the chunk.
    """

    text: str
    highlights: tuple[tuple[int, int], ...]


@dataclass(frozen=True)
class SearchResult:
    chunk_id: int
    score: float
    keyword_rank: int | None
    vector_rank: int | None
    document_id: int
    document_title: str | None
    doc_class: str
    doc_date: str | None
    doc_date_source: str | None
    page_start: int | None
    page_end: int | None
    char_start: int
    char_end: int
    ocr_confidence: float | None
    snippet: Snippet


def fts_query(query: str) -> str | None:
    """Turn user input into an FTS5 query, or None if it has no searchable terms.

    Each word and each double-quoted phrase becomes an FTS5 string, so
    punctuation and FTS5 operators in the input are matched as text, never
    parsed as syntax. Terms are joined with OR: BM25 ranks chunks that match
    more terms higher, and a natural-language question still finds chunks
    that lack some of its words.
    """
    terms = []
    for match in _QUERY_PART.finditer(query):
        term = match.group(1) if match.group(1) is not None else match.group(2)
        if _WORD.search(term):
            terms.append('"' + term.replace('"', '""') + '"')
    return " OR ".join(terms) if terms else None


def _placeholders(count: int) -> str:
    return ", ".join("?" for _ in range(count))


def filter_clause(filters: SearchFilters) -> tuple[str, list[object]]:
    """SQL condition on `c` (chunk) and `d` (document) for the filters, and its parameters.

    Always includes the content-route restriction.
    """
    routes = sorted(CONTENT_ROUTES)
    conditions = [f"d.processing_route IN ({_placeholders(len(routes))})"]
    params: list[object] = [*routes]

    if filters.date_from is not None or filters.date_to is not None:
        # doc_date is always YYYY-MM-DD (migration 0007), so text comparison orders dates.
        in_range = ["d.doc_date IS NOT NULL"]
        if filters.date_from is not None:
            in_range.append("d.doc_date >= ?")
            params.append(filters.date_from)
        if filters.date_to is not None:
            in_range.append("d.doc_date <= ?")
            params.append(filters.date_to)
        condition = " AND ".join(in_range)
        if filters.include_undated:
            condition = f"d.doc_date IS NULL OR ({condition})"
        conditions.append(f"({condition})")

    if filters.doc_classes:
        classes = sorted(filters.doc_classes)
        conditions.append(f"d.doc_class IN ({_placeholders(len(classes))})")
        params.extend(classes)

    for entity_id in sorted(filters.entity_ids):
        conditions.append(
            "d.id IN (SELECT mc.document_id FROM entity_mention m "
            "JOIN chunk mc ON mc.id = m.chunk_id "
            "WHERE m.entity_id = ? AND m.status != 'rejected')"
        )
        params.append(entity_id)

    if filters.min_ocr_confidence is not None:
        conditions.append("(c.ocr_confidence IS NULL OR c.ocr_confidence >= ?)")
        params.append(filters.min_ocr_confidence)

    return " AND ".join(conditions), params


def keyword_ranking(
    conn: sqlite3.Connection, query: str, limit: int, filters: SearchFilters = NO_FILTERS
) -> list[int]:
    """Chunk IDs that pass the filters and match the query, best BM25 first, at most `limit`."""
    match = fts_query(query)
    if match is None:
        return []
    condition, params = filter_clause(filters)
    rows = conn.execute(
        "SELECT f.rowid AS chunk_id FROM chunk_fts f "
        "JOIN chunk c ON c.id = f.rowid JOIN document d ON d.id = c.document_id "
        f"WHERE chunk_fts MATCH ? AND {condition} "
        "ORDER BY f.rank, f.rowid LIMIT ?",
        [match, *params, limit],
    ).fetchall()
    return [row["chunk_id"] for row in rows]


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone()
    return row is not None


def vector_ranking(
    conn: sqlite3.Connection,
    embedder: QueryEmbedder,
    settings: VectorSettings,
    query: str,
    limit: int,
    filters: SearchFilters = NO_FILTERS,
) -> list[int]:
    """Chunk IDs that pass the filters, nearest the query embedding first, at most `limit`.

    The filters restrict the neighbour search itself, so `limit` IDs come
    back whenever that many filtered chunks have vectors.

    Raises:
        SearchError: if the model has no vector table yet, or the gateway
            returns a vector of the wrong dimension.
        GatewayError: if the query cannot be embedded.
    """
    if not query.strip():
        return []
    table = vector_table_name(settings.model, settings.dimensions)
    if not _table_exists(conn, table):
        raise SearchError(
            f"no embeddings for model {settings.model} ({table}); run the embedding stage first"
        )
    result = embedder.embed([settings.query_prefix + query], settings.model)
    if result.dimensions != settings.dimensions:
        raise SearchError(
            f"model {settings.model} returned {result.dimensions} dimensions; "
            f"models.embedding_dimensions is {settings.dimensions}"
        )
    condition, params = filter_clause(filters)
    within = (
        f"SELECT c.id FROM chunk c JOIN document d ON d.id = c.document_id WHERE {condition}",
        params,
    )
    return [
        chunk_id for chunk_id, _ in nearest(conn, table, result.embeddings[0], limit, within)
    ]


@dataclass(frozen=True)
class _Fused:
    chunk_id: int
    score: float
    keyword_rank: int | None
    vector_rank: int | None


def reciprocal_rank_fusion(
    keyword: Sequence[int], vector: Sequence[int], k: int = RRF_K
) -> list[_Fused]:
    """Merge two rankings by RRF. Ranks are 1-based. Ties go to the lower chunk ID."""
    keyword_ranks = {chunk_id: rank for rank, chunk_id in enumerate(keyword, start=1)}
    vector_ranks = {chunk_id: rank for rank, chunk_id in enumerate(vector, start=1)}
    fused = []
    for chunk_id in keyword_ranks.keys() | vector_ranks.keys():
        kw = keyword_ranks.get(chunk_id)
        vec = vector_ranks.get(chunk_id)
        score = sum(1.0 / (k + rank) for rank in (kw, vec) if rank is not None)
        fused.append(_Fused(chunk_id, score, kw, vec))
    fused.sort(key=lambda item: (-item.score, item.chunk_id))
    return fused


def _parse_marked(marked: str) -> Snippet:
    """Strip highlight markers from an FTS5 snippet and record their offsets."""
    text: list[str] = []
    highlights: list[tuple[int, int]] = []
    length = 0
    start: int | None = None
    for char in marked:
        if char == _MARK_OPEN:
            start = length
        elif char == _MARK_CLOSE:
            if start is not None and length > start:
                highlights.append((start, length))
            start = None
        else:
            text.append(char)
            length += 1
    return Snippet("".join(text), tuple(highlights))


def _plain_snippet(text: str) -> Snippet:
    """The start of the chunk, for a result with no keyword match to centre on."""
    text = " ".join(text.split())
    if len(text) <= SNIPPET_FALLBACK_CHARS:
        return Snippet(text, ())
    cut = text.rfind(" ", 0, SNIPPET_FALLBACK_CHARS)
    return Snippet(text[: cut if cut > 0 else SNIPPET_FALLBACK_CHARS] + _ELLIPSIS, ())


def _keyword_snippets(
    conn: sqlite3.Connection, query: str, chunk_ids: Sequence[int]
) -> dict[int, Snippet]:
    """Highlighted snippets for those chunks that match the query's terms.

    Uses FTS5's own snippet(), so highlighted terms are exactly the tokens the
    keyword search matched, diacritic folding included. This also applies to
    chunks found only by vector search that happen to contain query terms.
    """
    match = fts_query(query)
    if match is None or not chunk_ids:
        return {}
    rows = conn.execute(
        f"SELECT rowid, snippet(chunk_fts, 0, ?, ?, ?, ?) AS marked FROM chunk_fts "
        f"WHERE chunk_fts MATCH ? AND rowid IN ({_placeholders(len(chunk_ids))})",
        [_MARK_OPEN, _MARK_CLOSE, _ELLIPSIS, SNIPPET_TOKENS, match, *chunk_ids],
    ).fetchall()
    return {row["rowid"]: _parse_marked(row["marked"]) for row in rows}


def _results(
    conn: sqlite3.Connection, query: str, fused: Sequence[_Fused]
) -> list[SearchResult]:
    if not fused:
        return []
    ids = [item.chunk_id for item in fused]
    rows = {
        row["id"]: row
        for row in conn.execute(
            "SELECT c.id, c.document_id, c.page_start, c.page_end, c.char_start, c.char_end, "
            "c.ocr_confidence, c.text, d.title, d.doc_class, d.doc_date, d.doc_date_source "
            "FROM chunk c JOIN document d ON d.id = c.document_id "
            f"WHERE c.id IN ({_placeholders(len(ids))})",
            ids,
        )
    }
    snippets = _keyword_snippets(conn, query, ids)
    results = []
    for item in fused:
        row = rows.get(item.chunk_id)
        if row is None:  # deleted between ranking and lookup
            continue
        results.append(
            SearchResult(
                chunk_id=item.chunk_id,
                score=item.score,
                keyword_rank=item.keyword_rank,
                vector_rank=item.vector_rank,
                document_id=row["document_id"],
                document_title=row["title"],
                doc_class=row["doc_class"],
                doc_date=row["doc_date"],
                doc_date_source=row["doc_date_source"],
                page_start=row["page_start"],
                page_end=row["page_end"],
                char_start=row["char_start"],
                char_end=row["char_end"],
                ocr_confidence=row["ocr_confidence"],
                snippet=snippets.get(item.chunk_id) or _plain_snippet(row["text"]),
            )
        )
    return results


def search(
    conn: sqlite3.Connection,
    query: str,
    *,
    mode: str = MODE_HYBRID,
    limit: int = 10,
    candidates: int = 50,
    embedder: QueryEmbedder | None = None,
    vector: VectorSettings | None = None,
    filters: SearchFilters = NO_FILTERS,
) -> list[SearchResult]:
    """Search chunks that pass the filters, best first.

    Each retriever contributes its top `candidates` chunks; the best `limit`
    after fusion are returned. Keyword mode needs no embedder.

    Raises:
        ValueError: for an unknown mode, non-positive limits, or a vector
            mode without an embedder and settings.
        SearchError, GatewayError: see vector_ranking.
    """
    if mode not in MODES:
        raise ValueError(f"mode must be one of {', '.join(MODES)}")
    if limit < 1 or candidates < 1:
        raise ValueError("limit and candidates must be positive")
    uses_vector = mode in (MODE_HYBRID, MODE_VECTOR)
    if uses_vector and (embedder is None or vector is None):
        raise ValueError(f"{mode} mode needs an embedder and vector settings")

    depth = max(candidates, limit)
    keyword = keyword_ranking(conn, query, depth, filters) if mode != MODE_VECTOR else []
    nearest_ids: list[int] = []
    if uses_vector:
        assert embedder is not None and vector is not None
        nearest_ids = vector_ranking(conn, embedder, vector, query, depth, filters)
    fused = reciprocal_rank_fusion(keyword, nearest_ids)[:limit]
    log.debug(
        "search mode=%s keyword=%d vector=%d returned=%d",
        mode, len(keyword), len(nearest_ids), len(fused),
    )
    return _results(conn, query, fused)
