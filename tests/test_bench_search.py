"""Tests for the search evaluation harness (STORY-10.2)."""

import json
import sqlite3
from collections.abc import Sequence
from pathlib import Path

import pytest

from conftest import CONFIG_TEMPLATE
from document_store.bench.search import (
    EvalQuery,
    Passage,
    QuerySetError,
    Target,
    evaluate,
    load_query_set,
    main,
    matches,
    parse_query_set,
    render_markdown,
    resolve_query,
)
from document_store.db.connection import connect
from document_store.db.migrate import migrate
from document_store.db.vector import ensure_vector_table, insert_embeddings
from document_store.gateway import EmbedResult
from document_store.search.service import (
    MODE_HYBRID,
    MODE_KEYWORD,
    MODE_VECTOR,
    SearchResult,
    Snippet,
    VectorSettings,
)

ORIGINALS = Path("/case/originals")
MODEL = "bge-m3"
VECTOR = VectorSettings(model=MODEL, dimensions=3)


class FixedVector:
    def embed(self, texts: Sequence[str], model: str) -> EmbedResult:
        return EmbedResult(embeddings=[[1.0, 0.0, 0.0]], model=model, dimensions=3)


def _add_file(conn: sqlite3.Connection, file_id: int, path: str) -> int:
    conn.execute(
        "INSERT INTO source_file (id, sha256, size_bytes, imported_at) "
        "VALUES (?, ?, 1, '2025-01-01T00:00:00+00:00')",
        (file_id, f"hash-{file_id}"),
    )
    conn.execute(
        "INSERT INTO source_file_location (source_file_id, path, first_seen_at) "
        "VALUES (?, ?, '2025-01-01T00:00:00+00:00')",
        (file_id, path),
    )
    conn.execute(
        "INSERT INTO document (id, source_file_id, title, doc_class, processing_route, created_at) "
        "VALUES (?, ?, ?, 'correspondence', 'standard', '2025-01-01T00:00:00+00:00')",
        (file_id, file_id, Path(path).name),
    )
    return file_id


def _add_chunk(
    conn: sqlite3.Connection, document_id: int, ordinal: int, text: str,
    pages: tuple[int, int] | None = None,
) -> int:
    page_start, page_end = pages if pages else (None, None)
    cursor = conn.execute(
        "INSERT INTO chunk (document_id, ordinal, page_start, page_end, text, char_start, "
        "char_end, chunk_method) VALUES (?, ?, ?, ?, ?, 0, ?, 'test')",
        (document_id, ordinal, page_start, page_end, text, len(text)),
    )
    assert cursor.lastrowid is not None
    return cursor.lastrowid


def _result(document_id: int, pages: tuple[int | None, int | None]) -> SearchResult:
    return SearchResult(
        chunk_id=1, score=1.0, keyword_rank=1, vector_rank=None, document_id=document_id,
        document_title=None, doc_class="correspondence", doc_date=None, doc_date_source=None,
        page_start=pages[0], page_end=pages[1], char_start=0, char_end=1,
        ocr_confidence=None, snippet=Snippet("", ()),
    )


# -- Query set parsing ----------------------------------------------------------


def test_query_set_is_read_from_toml(tmp_path: Path) -> None:
    path = tmp_path / "queries.toml"
    path.write_text(
        '[[query]]\nid = "q01"\ntext = "When was access raised?"\n'
        '[[query.passage]]\nsource = "correspondence/letter.pdf"\npage = 2\n'
        '[[query.passage]]\nsource = "emails/reply.eml"\n',
        encoding="utf-8",
    )

    assert load_query_set(path) == [
        EvalQuery(
            id="q01",
            text="When was access raised?",
            passages=(Passage("correspondence/letter.pdf", 2), Passage("emails/reply.eml")),
        )
    ]


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ({}, "has no"),
        ({"query": [{"text": "x", "passage": [{"source": "a"}]}]}, "needs an id"),
        ({"query": [{"id": "q", "passage": [{"source": "a"}]}]}, "needs text"),
        ({"query": [{"id": "q", "text": "x"}]}, "at least one"),
        ({"query": [{"id": "q", "text": "x", "passage": [{"page": 1}]}]}, "source path"),
        ({"query": [{"id": "q", "text": "x", "passage": [{"source": "a", "page": 0}]}]}, "page"),
        ({"query": [{"id": "q", "text": "x", "passage": [{"source": "a", "quote": "y"}]}]},
         "unknown passage key"),
        ({"query": [{"id": "q", "text": "x", "passage": [{"source": "a"}]}] * 2}, "duplicate"),
    ],
)
def test_malformed_query_set_is_rejected(raw: dict, message: str) -> None:
    with pytest.raises(QuerySetError, match=message):
        parse_query_set(raw)


def test_missing_query_set_is_reported(tmp_path: Path) -> None:
    with pytest.raises(QuerySetError, match="not found"):
        load_query_set(tmp_path / "absent.toml")


# -- Resolving and matching -------------------------------------------------------


def test_source_resolves_by_path_under_originals(conn: sqlite3.Connection) -> None:
    doc = _add_file(conn, 1, str(ORIGINALS / "correspondence" / "letter.pdf"))
    query = EvalQuery("q", "x", (Passage("correspondence/letter.pdf", 2),))

    resolved = resolve_query(conn, ORIGINALS, query)

    assert resolved.error is None
    assert resolved.targets == (Target(frozenset({doc}), 2),)


def test_source_resolves_by_trailing_path_when_originals_moved(conn: sqlite3.Connection) -> None:
    doc = _add_file(conn, 1, "/old/mount/originals/correspondence/letter.pdf")

    resolved = resolve_query(conn, ORIGINALS, EvalQuery("q", "x", (Passage("correspondence/letter.pdf"),)))

    assert resolved.targets == (Target(frozenset({doc}), None),)


def test_unknown_source_leaves_query_unresolved(conn: sqlite3.Connection) -> None:
    resolved = resolve_query(conn, ORIGINALS, EvalQuery("q", "x", (Passage("missing.pdf"),)))

    assert resolved.error is not None
    assert "missing.pdf" in resolved.error


def test_ambiguous_source_leaves_query_unresolved(conn: sqlite3.Connection) -> None:
    _add_file(conn, 1, "/a/letter.pdf")
    _add_file(conn, 2, "/b/letter.pdf")

    resolved = resolve_query(conn, ORIGINALS, EvalQuery("q", "x", (Passage("letter.pdf"),)))

    assert resolved.error is not None
    assert "2 files" in resolved.error


@pytest.mark.parametrize(
    ("pages", "page", "expected"),
    [
        ((2, 3), 2, True),
        ((2, 3), 3, True),
        ((2, 3), 4, False),
        ((5, None), 5, True),
        ((None, None), 1, False),
        ((None, None), None, True),
        ((7, 7), None, True),
    ],
)
def test_page_range_must_cover_the_passage_page(
    pages: tuple[int | None, int | None], page: int | None, expected: bool
) -> None:
    assert matches(_result(1, pages), Target(frozenset({1}), page)) is expected


def test_chunk_of_another_document_does_not_match() -> None:
    assert not matches(_result(2, (1, 1)), Target(frozenset({1}), None))


# -- Evaluation -------------------------------------------------------------------


@pytest.fixture
def corpus(conn: sqlite3.Connection) -> sqlite3.Connection:
    letter = _add_file(conn, 1, str(ORIGINALS / "letter.pdf"))
    order = _add_file(conn, 2, str(ORIGINALS / "order.pdf"))
    first = _add_chunk(conn, letter, 0, "We raise the question of access to the children.", (1, 1))
    second = _add_chunk(conn, letter, 1, "Arrangements for the summer holidays.", (2, 2))
    third = _add_chunk(conn, order, 0, "The court orders weekly access on Saturdays.", (1, 1))
    table = ensure_vector_table(conn, MODEL, 3)
    insert_embeddings(
        conn, table,
        [(first, [0.0, 1.0, 0.0]), (second, [0.9, 0.1, 0.0]), (third, [0.0, 0.0, 1.0])],
    )
    conn.commit()
    return conn


def _resolved(conn: sqlite3.Connection, *queries: EvalQuery):
    return [resolve_query(conn, ORIGINALS, q) for q in queries]


def test_passage_in_top_k_passes_and_missed_passage_reports_its_rank(
    corpus: sqlite3.Connection,
) -> None:
    queries = _resolved(
        corpus,
        EvalQuery("hit", "holidays", (Passage("letter.pdf", 2),)),
        EvalQuery("miss", "access", (Passage("letter.pdf", 2),)),
    )

    report = evaluate(corpus, queries, [MODE_KEYWORD], top_k=1, depth=10)

    outcomes = {o.query_id: o for o in report.outcomes}
    assert outcomes["hit"].passed and outcomes["hit"].rank == 1
    assert not outcomes["miss"].passed and outcomes["miss"].rank is None
    [summary] = report.summaries
    assert (summary.queries, summary.passed, summary.pass_rate) == (2, 1, 0.5)
    assert summary.mean_reciprocal_rank == 0.5
    assert [f.query_id for f in report.failures()] == ["miss"]


def test_any_passage_of_a_query_counts(corpus: sqlite3.Connection) -> None:
    queries = _resolved(
        corpus,
        EvalQuery("q", "Saturdays", (Passage("letter.pdf", 2), Passage("order.pdf"))),
    )

    report = evaluate(corpus, queries, [MODE_KEYWORD], top_k=1)

    assert report.outcomes[0].passed


def test_each_mode_is_evaluated_and_summarised(corpus: sqlite3.Connection) -> None:
    queries = _resolved(corpus, EvalQuery("q", "holidays", (Passage("letter.pdf", 2),)))

    report = evaluate(
        corpus, queries, [MODE_HYBRID, MODE_KEYWORD, MODE_VECTOR],
        embedder=FixedVector(), vector=VECTOR, top_k=1,
    )

    assert [s.mode for s in report.summaries] == [MODE_HYBRID, MODE_KEYWORD, MODE_VECTOR]
    assert all(o.passed for o in report.outcomes)


def test_unresolved_queries_are_reported_and_not_counted(corpus: sqlite3.Connection) -> None:
    queries = _resolved(
        corpus,
        EvalQuery("ok", "holidays", (Passage("letter.pdf"),)),
        EvalQuery("typo", "holidays", (Passage("leter.pdf"),)),
    )

    report = evaluate(corpus, queries, [MODE_KEYWORD])

    assert report.summaries[0].queries == 1
    assert [query_id for query_id, _ in report.unresolved] == ["typo"]
    markdown = render_markdown(report, [q.query for q in queries], {})
    assert "Unresolved queries (1, not counted)" in markdown
    assert "leter.pdf" in markdown


def test_failures_are_listed_with_query_text(corpus: sqlite3.Connection) -> None:
    queries = _resolved(corpus, EvalQuery("q7", "access", (Passage("letter.pdf", 2),)))

    report = evaluate(corpus, queries, [MODE_KEYWORD], depth=10)
    markdown = render_markdown(report, [q.query for q in queries], {"run at": "now"})

    assert "| Mode | Queries | Passed (top 5) | Pass rate" in markdown
    assert "| keyword | 1 | 0 | 0.0% |" in markdown
    assert "| q7 | keyword | not in top 10 | access |" in markdown


def test_depth_below_top_k_is_rejected(corpus: sqlite3.Connection) -> None:
    with pytest.raises(ValueError):
        evaluate(corpus, [], [MODE_KEYWORD], top_k=5, depth=3)


# -- Command line -----------------------------------------------------------------


def test_cli_writes_results_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    database = tmp_path / "case.sqlite"
    originals = tmp_path / "originals"
    db = connect(database)
    migrate(db)
    _add_file(db, 1, str(originals / "letter.pdf"))
    _add_chunk(db, 1, 0, "Arrangements for the summer holidays.", (2, 2))
    db.commit()
    db.close()

    config = tmp_path / "config.toml"
    config.write_text(CONFIG_TEMPLATE.format(project_dir=tmp_path), encoding="utf-8")
    queries = tmp_path / "eval" / "queries.toml"
    queries.parent.mkdir()
    queries.write_text(
        '[[query]]\nid = "q01"\ntext = "holidays"\n'
        '[[query.passage]]\nsource = "letter.pdf"\npage = 2\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("LLM_GATEWAY_KEY", "test-key")

    code = main([str(queries), "--config", str(config), "--modes", "keyword"])

    assert code == 0
    data = json.loads((queries.parent / "results.json").read_text(encoding="utf-8"))
    assert data["summaries"][0]["pass_rate"] == 1.0
    assert "embedding model" not in data["run"]
    assert (queries.parent / "results.md").is_file()
    assert "| keyword | 1 | 1 | 100.0% |" in capsys.readouterr().out


def test_cli_reports_malformed_query_set(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    queries = tmp_path / "queries.toml"
    queries.write_text("[[query]]\nid = 'q'\n", encoding="utf-8")

    assert main([str(queries)]) == 2
    assert "query set error" in capsys.readouterr().err
