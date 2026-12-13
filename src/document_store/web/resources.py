"""Settings and database access for pages.

- Settings are loaded once per process and configuration file, and shared by
  every session (Settings is immutable). The launcher puts the file's
  absolute path in DOCUMENT_STORE_CONFIG; without it, config/config.toml in
  the working directory is used, as by the command-line tools.
- A database connection lasts for one page run: open it with
  `with db_connection() as conn:`. Streamlit runs each page run on a new
  thread and sqlite3 connections may not cross threads, so connections are
  never cached. Opening one takes milliseconds, and a fresh connection always
  sees schema changes made by a command-line migration. WAL mode lets a page
  read while a command-line stage writes.
- A gateway client for vector search (STORY-4.9) belongs here too, cached
  with st.cache_resource: httpx clients are safe to share between threads.
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import streamlit as st

from document_store.config import DEFAULT_CONFIG_PATH, Settings, load_settings
from document_store.db.connection import connect
from document_store.web.options import CONFIG_ENV


def config_path() -> Path:
    """The configuration file the app uses, as an absolute path."""
    return Path(os.environ.get(CONFIG_ENV) or DEFAULT_CONFIG_PATH).resolve()


@st.cache_resource(show_spinner=False)
def _load_settings(path: str) -> Settings:
    return load_settings(Path(path))


def get_settings() -> Settings:
    """Settings from config_path(), loaded on first use.

    Raises:
        ConfigError: if the file is missing or malformed. Failures are not
            cached, so a corrected file is picked up on the next page run.
    """
    return _load_settings(str(config_path()))


@contextmanager
def db_connection() -> Iterator[sqlite3.Connection]:
    """A connection to the configured database for the current page run.

    Raises:
        ConfigError: as get_settings.
        FileNotFoundError: if the database does not exist. Opening it would
            create an empty file.
    """
    database = get_settings().paths.database
    if not database.is_file():
        raise FileNotFoundError(f"database not found: {database}")
    conn = connect(database)
    try:
        yield conn
    finally:
        conn.close()
