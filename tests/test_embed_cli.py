"""Tests for the embedding command line (STORY-4.5)."""

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from conftest import FakeEmbedder, insert_chunk
from document_store.db.connection import connect
from document_store.db.migrate import migrate
from document_store.embedding import cli
from document_store.gateway import GatewayAuthError, GatewayUnavailableError

CHUNK_TEXTS = ["Paragraph about the hearing date", "Paragraph about the respondent"]


@pytest.fixture
def database(tmp_path: Path) -> Path:
    path = tmp_path / "case.sqlite"
    connection = connect(path)
    try:
        migrate(connection)
        for ordinal, text in enumerate(CHUNK_TEXTS):
            insert_chunk(connection, text, ordinal=ordinal)
        connection.commit()
    finally:
        connection.close()
    return path


def _use(monkeypatch: pytest.MonkeyPatch, client: FakeEmbedder) -> None:
    monkeypatch.setattr(cli, "GatewayClient", lambda _config: client)


def _run_row(database: Path) -> sqlite3.Row:
    connection = connect(database)
    try:
        return connection.execute(
            "SELECT model_id, parameters, finished_at FROM processing_run WHERE stage = 'embed'"
        ).fetchone()
    finally:
        connection.close()


def _summary(row: sqlite3.Row) -> dict[str, Any]:
    return json.loads(row["parameters"])["summary"]


def test_run_embeds_chunks_and_records_model_count_and_duration(
    config_file: Path, database: Path, tmp_path: Path, monkeypatch
) -> None:
    _use(monkeypatch, FakeEmbedder(dimensions=1024))

    assert cli.main(["--config", str(config_file)]) == cli.EXIT_OK

    row = _run_row(database)
    assert row["model_id"] == "bge-m3"
    assert row["finished_at"] is not None
    parameters = json.loads(row["parameters"])
    assert parameters["vector_table"] == "chunk_embedding_bge_m3_1024"
    assert parameters["dimensions"] == 1024
    summary = parameters["summary"]
    assert summary["chunks_embedded"] == 2
    assert summary["stopped"] is None
    assert isinstance(summary["duration_seconds"], float)

    # Privacy rule: chunk text never reaches the run log.
    (log_file,) = (tmp_path / "logs").glob("embed-*.log")
    log_text = log_file.read_text(encoding="utf-8")
    assert all(text not in log_text for text in CHUNK_TEXTS)


def test_limit_is_passed_through(config_file: Path, database: Path, monkeypatch) -> None:
    client = FakeEmbedder(dimensions=1024)
    _use(monkeypatch, client)

    assert cli.main(["--config", str(config_file), "--limit", "1"]) == cli.EXIT_OK

    assert client.calls == [[CHUNK_TEXTS[0]]]
    assert json.loads(_run_row(database)["parameters"])["limit"] == 1


def test_limit_must_be_positive(config_file: Path) -> None:
    with pytest.raises(SystemExit):
        cli.main(["--config", str(config_file), "--limit", "0"])


def test_gateway_outage_finishes_run_as_incomplete(
    config_file: Path, database: Path, monkeypatch, capsys
) -> None:
    outage = GatewayUnavailableError("gateway /embed unavailable after 3 attempt(s): status 503")
    _use(monkeypatch, FakeEmbedder(dimensions=1024, fail_on={1: outage}))

    assert cli.main(["--config", str(config_file)]) == cli.EXIT_INCOMPLETE

    row = _run_row(database)
    assert row["finished_at"] is not None
    assert _summary(row)["stopped"] == "gateway_unavailable"
    assert "run again to continue" in capsys.readouterr().err


def test_auth_failure_is_a_configuration_error(
    config_file: Path, database: Path, monkeypatch
) -> None:
    error = GatewayAuthError("gateway rejected the API key (401); check LLM_GATEWAY_KEY")
    _use(monkeypatch, FakeEmbedder(dimensions=1024, fail_on={1: error}))

    assert cli.main(["--config", str(config_file)]) == cli.EXIT_CONFIG_ERROR
    assert _summary(_run_row(database))["stopped"] == "auth_error"


def test_crash_still_finishes_run(config_file: Path, database: Path, monkeypatch) -> None:
    _use(monkeypatch, FakeEmbedder(dimensions=1024, fail_on={1: RuntimeError("boom")}))

    assert cli.main(["--config", str(config_file)]) == cli.EXIT_UNEXPECTED

    row = _run_row(database)
    assert row["finished_at"] is not None
    assert _summary(row)["stopped"] == "crashed"
