"""The locked Streamlit options (STORY-12.3) and the project config file agree."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest
from streamlit import config

from document_store.web.options import LOCKED_OPTIONS, LOOPBACK_ADDRESS, env_var_name

PROJECT_CONFIG = Path(__file__).resolve().parents[1] / ".streamlit" / "config.toml"


def _flatten(raw: dict) -> dict[str, object]:
    return {
        f"{section}.{name}": value
        for section, options in raw.items()
        for name, value in options.items()
    }


def test_project_config_matches_locked_options() -> None:
    with PROJECT_CONFIG.open("rb") as fh:
        project = _flatten(tomllib.load(fh))
    assert project == LOCKED_OPTIONS


def test_binds_loopback_and_sends_no_usage_statistics() -> None:
    assert LOCKED_OPTIONS["server.address"] == LOOPBACK_ADDRESS == "127.0.0.1"
    assert LOCKED_OPTIONS["browser.gatherUsageStats"] is False


@pytest.mark.parametrize("option", sorted(LOCKED_OPTIONS))
def test_locked_option_exists_in_streamlit(option: str) -> None:
    """A Streamlit upgrade that renames an option must fail here, not be ignored."""
    config.get_config_options()
    assert option in config._config_options
    assert env_var_name(option) == config._config_options[option].env_var
