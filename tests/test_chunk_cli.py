"""Tests for the chunking command line."""

import json
import shutil
from pathlib import Path

from document_store.chunking import cli
from document_store.db.connection import connect
from document_store.db.migrate import migrate
from document_store.ingest.documents import create_or_update_document
from document_store.ingest.register import register_file


def _fail() -> None:
    raise AssertionError("OCR engine should not be created; no page needs OCR")


def test_chunk_run_stores_chunks_and_records_run(
    config_file: Path, tmp_path: Path, fixtures_dir: Path, monkeypatch
) -> None:
    monkeypatch.setattr(cli, "create_engine", _fail)
    originals = tmp_path / "originals"
    originals.mkdir()
    shutil.copy(fixtures_dir / "sample.docx", originals / "letter.docx")

    connection = connect(tmp_path / "case.sqlite")
    try:
        migrate(connection)
        source = register_file(connection, originals / "letter.docx").source_file_id
        create_or_update_document(connection, source, "correspondence", "standard", "letter.docx")
    finally:
        connection.close()

    assert cli.main(["--config", str(config_file)]) == cli.EXIT_OK

    connection = connect(tmp_path / "case.sqlite")
    try:
        chunks = connection.execute("SELECT text FROM chunk").fetchall()
        run = connection.execute(
            "SELECT model_id, parameters, finished_at FROM processing_run WHERE stage = 'chunk'"
        ).fetchone()
    finally:
        connection.close()

    assert len(chunks) == 1
    assert run["finished_at"] is not None
    assert run["model_id"] == "structure-v1"
    parameters = json.loads(run["parameters"])
    assert parameters["max_chars"] == 2000
    assert parameters["summary"]["chunks_stored"] == 1

    # Privacy rule: chunk text never reaches the run log.
    (log_file,) = (tmp_path / "logs").glob("chunk-*.log")
    assert "numbered paragraph" not in log_file.read_text(encoding="utf-8")


def test_invalid_overlap_is_a_configuration_error(config_file: Path, capsys) -> None:
    text = config_file.read_text(encoding="utf-8").replace("overlap_chars = 200", "overlap_chars = 2000")
    config_file.write_text(text, encoding="utf-8")

    assert cli.main(["--config", str(config_file)]) == cli.EXIT_CONFIG_ERROR
    assert "overlap_chars" in capsys.readouterr().err
