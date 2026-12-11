"""Tests for the search command line (STORY-4.7)."""

import json
from pathlib import Path

import pytest

from conftest import FakeEmbedder, insert_chunk
from document_store.db.connection import connect
from document_store.db.migrate import migrate
from document_store.db.vector import ensure_vector_table, insert_embeddings
from document_store.gateway import GatewayUnavailableError
from document_store.search import cli

DIMENSIONS = 1024  # models.embedding_dimensions in the test config


@pytest.fixture
def database(tmp_path: Path) -> Path:
    path = tmp_path / "case.sqlite"
    connection = connect(path)
    try:
        migrate(connection)
        first = insert_chunk(connection, "The deposit was withheld by O'Brien.", ordinal=0)
        second = insert_chunk(connection, "The hearing is listed for June.", ordinal=1)
        table = ensure_vector_table(connection, "bge-m3", DIMENSIONS)
        insert_embeddings(
            connection, table, [(first, [1.0] * DIMENSIONS), (second, [0.0] * DIMENSIONS)]
        )
        connection.commit()
    finally:
        connection.close()
    return path


def _use(monkeypatch: pytest.MonkeyPatch, client: object) -> None:
    monkeypatch.setattr(cli, "GatewayClient", lambda _config: client)


def test_keyword_mode_prints_highlighted_results(
    config_file: Path, database: Path, monkeypatch, capsys
) -> None:
    _use(monkeypatch, FakeEmbedder(DIMENSIONS, fail_on={1: AssertionError("no gateway call")}))

    code = cli.main(["--config", str(config_file), "--mode", "keyword", "O'Brien"])

    out = capsys.readouterr().out
    assert code == cli.EXIT_OK
    assert "«O'Brien»" in out
    assert "hearing" not in out


def test_hybrid_json_output_carries_both_ranks(
    config_file: Path, database: Path, monkeypatch, capsys
) -> None:
    embedder = FakeEmbedder(DIMENSIONS)
    _use(monkeypatch, embedder)

    code = cli.main(["--config", str(config_file), "--json", "deposit"])

    results = json.loads(capsys.readouterr().out)
    assert code == cli.EXIT_OK
    assert embedder.calls == [["deposit"]]
    assert [r["chunk_id"] for r in results] == [1, 2]
    assert (results[0]["keyword_rank"], results[0]["vector_rank"]) == (1, 1)
    assert results[1]["keyword_rank"] is None
    assert results[0]["snippet"]["highlights"]


def test_gateway_failure_suggests_keyword_mode(
    config_file: Path, database: Path, monkeypatch, capsys
) -> None:
    _use(monkeypatch, FakeEmbedder(DIMENSIONS, fail_on={1: GatewayUnavailableError("down")}))

    code = cli.main(["--config", str(config_file), "--mode", "vector", "deposit"])

    assert code == cli.EXIT_SEARCH_FAILED
    assert "--mode keyword" in capsys.readouterr().err


def test_missing_database_is_reported_and_not_created(
    config_file: Path, tmp_path: Path, capsys
) -> None:
    code = cli.main(["--config", str(config_file), "--mode", "keyword", "deposit"])

    assert code == cli.EXIT_CONFIG_ERROR
    assert "database not found" in capsys.readouterr().err
    assert not (tmp_path / "case.sqlite").exists()


def test_query_text_is_not_logged(
    config_file: Path, database: Path, monkeypatch, caplog
) -> None:
    _use(monkeypatch, FakeEmbedder(DIMENSIONS))
    caplog.set_level("DEBUG")

    cli.main(["--config", str(config_file), "withheld"])

    assert "withheld" not in caplog.text
