"""Settings and database access for web pages."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from conftest import CONFIG_TEMPLATE
from document_store.config import ConfigError
from document_store.db.connection import connect
from document_store.db.migrate import migrate
from document_store.web import resources
from document_store.web.options import CONFIG_ENV


@pytest.fixture
def project(
    tmp_path: Path, config_file: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Path]:
    monkeypatch.setenv(CONFIG_ENV, str(config_file))
    resources._load_settings.clear()
    yield tmp_path
    resources._load_settings.clear()


def _create_database(path: Path) -> None:
    conn = connect(path)
    migrate(conn)
    conn.close()


def test_config_path_defaults_to_project_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(CONFIG_ENV, raising=False)
    assert resources.config_path() == Path("config/config.toml").resolve()


def test_settings_are_loaded_once(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first = resources.get_settings()
    assert first.paths.database == project / "case.sqlite"
    # A cached result does not read the file again.
    monkeypatch.setenv("LLM_GATEWAY_KEY", "")
    assert resources.get_settings() is first


def test_config_error_is_not_cached(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(CONFIG_ENV, str(project / "missing.toml"))
    with pytest.raises(ConfigError):
        resources.get_settings()
    (project / "missing.toml").write_text(
        CONFIG_TEMPLATE.format(project_dir=project.as_posix()), encoding="utf-8"
    )
    assert resources.get_settings().paths.database == project / "case.sqlite"


def test_db_connection_is_closed_after_use(project: Path) -> None:
    _create_database(project / "case.sqlite")
    with resources.db_connection() as conn:
        assert conn.execute("SELECT count(*) FROM document").fetchone()[0] == 0
    with pytest.raises(Exception, match="closed"):
        conn.execute("SELECT 1")


def test_missing_database_is_not_created(project: Path) -> None:
    with pytest.raises(FileNotFoundError), resources.db_connection():
        pass
    assert not (project / "case.sqlite").exists()
