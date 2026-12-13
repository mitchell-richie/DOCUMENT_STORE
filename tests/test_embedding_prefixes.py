"""Tests for per-model embedding prefixes and model selection (STORY-4.6)."""

import json
import sqlite3
from pathlib import Path

import pytest

from conftest import CONFIG_TEMPLATE, FakeEmbedder, insert_chunk
from document_store.bench.search import embed_throughput
from document_store.config import ConfigError, EmbeddingModel, load_settings
from document_store.db.connection import connect
from document_store.db.migrate import migrate
from document_store.db.vector import vector_table_name
from document_store.embedding import cli
from document_store.embedding.pipeline import (
    STOPPED_PREFIX,
    EmbedSettings,
    EmbedSummary,
    embed_chunks,
    stored_prefix,
)
from document_store.ingest.runlog import finish_run, start_run
from document_store.search.service import MODE_VECTOR, VectorSettings, search

NOMIC = """
[embedding_models."nomic-embed-text"]
dimensions = 4
document_prefix = "search_document: "
query_prefix = "search_query: "
"""


def _config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: str) -> Path:
    monkeypatch.setenv("LLM_GATEWAY_KEY", "test-key")
    path = tmp_path / "config.toml"
    path.write_text(CONFIG_TEMPLATE.format(project_dir=tmp_path.as_posix()) + extra, encoding="utf-8")
    return path


# -- Configuration ----------------------------------------------------------------


def test_model_entry_gives_dimensions_and_prefixes(tmp_path, monkeypatch) -> None:
    settings = load_settings(_config(tmp_path, monkeypatch, NOMIC))

    assert settings.embedding_model("nomic-embed-text") == EmbeddingModel(
        "nomic-embed-text", 4, "search_document: ", "search_query: "
    )


def test_active_model_without_entry_has_no_prefixes(tmp_path, monkeypatch) -> None:
    settings = load_settings(_config(tmp_path, monkeypatch, ""))

    assert settings.embedding_model() == EmbeddingModel("bge-m3", 1024)


def test_active_model_entry_takes_dimensions_from_models(tmp_path, monkeypatch) -> None:
    extra = '[embedding_models."bge-m3"]\nquery_prefix = "q: "\n'

    model = load_settings(_config(tmp_path, monkeypatch, extra)).embedding_model()

    assert (model.dimensions, model.query_prefix, model.document_prefix) == (1024, "q: ", "")


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ('[embedding_models."bge-m3"]\ndimensions = 768\n', "differs from"),
        ('[embedding_models."other"]\nquery_prefix = "q: "\n', "positive integer"),
        ('[embedding_models."other"]\ndimensions = 4\nprefix = "x"\n', "unknown key"),
        ('[embedding_models."other"]\ndimensions = 4\nquery_prefix = 1\n', "must be a string"),
    ],
)
def test_invalid_model_entry_is_rejected(tmp_path, monkeypatch, extra: str, message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        load_settings(_config(tmp_path, monkeypatch, extra))


def test_unconfigured_other_model_is_rejected(tmp_path, monkeypatch) -> None:
    settings = load_settings(_config(tmp_path, monkeypatch, ""))

    with pytest.raises(ConfigError, match="no \\[embedding_models"):
        settings.embedding_model("nomic-embed-text")


# -- Embed stage ------------------------------------------------------------------


def _embed(conn: sqlite3.Connection, client: FakeEmbedder, prefix: str = "") -> EmbedSummary:
    summary = EmbedSummary()
    settings = EmbedSettings(model="m", dimensions=4, batch_size=10, document_prefix=prefix)
    embed_chunks(conn, client, settings, summary)
    return summary


def test_chunk_text_is_embedded_with_document_prefix(conn: sqlite3.Connection) -> None:
    insert_chunk(conn, "The hearing is adjourned.")
    conn.commit()
    client = FakeEmbedder()

    _embed(conn, client, prefix="search_document: ")

    assert client.calls == [["search_document: The hearing is adjourned."]]


def test_model_without_prefix_gets_unchanged_text(conn: sqlite3.Connection) -> None:
    insert_chunk(conn, "The hearing is adjourned.")
    conn.commit()
    client = FakeEmbedder()

    _embed(conn, client)

    assert client.calls == [["The hearing is adjourned."]]


def _record_run(conn: sqlite3.Connection, table: str, prefix: str | None, embedded: int) -> None:
    parameters: dict[str, object] = {"vector_table": table}
    if prefix is not None:
        parameters["document_prefix"] = prefix
    run_id = start_run(conn, stage="embed", parameters=parameters, model_id="m")
    finish_run(conn, run_id, {"chunks_embedded": embedded, "duration_seconds": 2.0})


def test_changed_prefix_stops_before_embedding(conn: sqlite3.Connection) -> None:
    table = vector_table_name("m", 4)
    insert_chunk(conn, "first", ordinal=0)
    conn.commit()
    _embed(conn, FakeEmbedder(), prefix="old: ")
    _record_run(conn, table, "old: ", 1)
    insert_chunk(conn, "second", ordinal=1)
    conn.commit()
    client = FakeEmbedder()

    summary = _embed(conn, client, prefix="new: ")

    assert summary.stopped == STOPPED_PREFIX
    assert client.calls == []


def test_same_prefix_continues(conn: sqlite3.Connection) -> None:
    table = vector_table_name("m", 4)
    insert_chunk(conn, "first", ordinal=0)
    conn.commit()
    _embed(conn, FakeEmbedder(), prefix="p: ")
    _record_run(conn, table, "p: ", 1)
    insert_chunk(conn, "second", ordinal=1)
    conn.commit()

    summary = _embed(conn, FakeEmbedder(), prefix="p: ")

    assert summary.stopped is None
    assert summary.chunks_embedded == 1


def test_stored_prefix_ignores_runs_that_stored_nothing(conn: sqlite3.Connection) -> None:
    table = vector_table_name("m", 4)
    insert_chunk(conn, "first")
    conn.commit()
    _embed(conn, FakeEmbedder())
    _record_run(conn, table, None, 1)  # before prefixes were recorded
    _record_run(conn, table, "new: ", 0)  # stopped run with another prefix

    assert stored_prefix(conn, table) == ""


def test_empty_table_has_no_stored_prefix(conn: sqlite3.Connection) -> None:
    _embed(conn, FakeEmbedder())  # creates the table, no chunks

    assert stored_prefix(conn, vector_table_name("m", 4)) is None


@pytest.fixture
def database(tmp_path: Path) -> Path:
    path = tmp_path / "case.sqlite"
    connection = connect(path)
    migrate(connection)
    insert_chunk(connection, "Paragraph about the hearing date")
    connection.commit()
    connection.close()
    return path


def test_cli_embeds_chosen_model_and_records_prefixes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, database: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = _config(tmp_path, monkeypatch, NOMIC)
    client = FakeEmbedder(dimensions=4)
    monkeypatch.setattr(cli, "GatewayClient", lambda _config: client)

    assert cli.main(["--config", str(config), "--model", "nomic-embed-text"]) == cli.EXIT_OK

    assert client.calls == [["search_document: Paragraph about the hearing date"]]
    connection = connect(database)
    row = connection.execute("SELECT model_id, parameters FROM processing_run").fetchone()
    connection.close()
    parameters = json.loads(row["parameters"])
    assert row["model_id"] == "nomic-embed-text"
    assert parameters["vector_table"] == vector_table_name("nomic-embed-text", 4)
    assert parameters["document_prefix"] == "search_document: "
    assert parameters["query_prefix"] == "search_query: "
    assert "throughput:" in capsys.readouterr().out


def test_cli_rejects_unconfigured_model(tmp_path, monkeypatch, database: Path) -> None:
    config = _config(tmp_path, monkeypatch, "")

    assert cli.main(["--config", str(config), "--model", "nomic-embed-text"]) == cli.EXIT_CONFIG_ERROR


# -- Search -----------------------------------------------------------------------


class RecordingEmbedder:
    def __init__(self) -> None:
        self.texts: list[str] = []

    def embed(self, texts, model):
        from document_store.gateway import EmbedResult

        self.texts.extend(texts)
        return EmbedResult(embeddings=[[1.0, 0.0, 0.0, 0.0]], model=model, dimensions=4)


@pytest.mark.parametrize(
    ("prefix", "sent"),
    [("search_query: ", "search_query: hearing date"), ("", "hearing date")],
)
def test_query_is_embedded_with_query_prefix(
    conn: sqlite3.Connection, prefix: str, sent: str
) -> None:
    insert_chunk(conn, "first")
    conn.commit()
    _embed(conn, FakeEmbedder())
    embedder = RecordingEmbedder()

    search(
        conn, "hearing date", mode=MODE_VECTOR, embedder=embedder,
        vector=VectorSettings(model="m", dimensions=4, query_prefix=prefix),
    )

    assert embedder.texts == [sent]


# -- Comparison report --------------------------------------------------------------


def test_embed_throughput_totals_runs_that_stored_vectors(conn: sqlite3.Connection) -> None:
    table = vector_table_name("m", 4)
    _record_run(conn, table, "", 10)  # 2 s each
    _record_run(conn, table, "", 30)
    _record_run(conn, table, "", 0)
    _record_run(conn, vector_table_name("other", 4), "", 99)

    assert embed_throughput(conn, table) == 10.0
    assert embed_throughput(conn, vector_table_name("none", 4)) is None
