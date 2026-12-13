"""The Streamlit app shell: navigation (STORY-12.1) and the binding guard (STORY-12.3)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from streamlit import config
from streamlit.testing.v1 import AppTest

from document_store.web import guard
from document_store.web.navigation import VIEWS, VIEWS_DIR

APP = Path(__file__).resolve().parents[1] / "src" / "document_store" / "web" / "app.py"


@pytest.fixture
def server_address() -> Iterator[None]:
    """Set server.address explicitly, so tests do not depend on the working
    directory's .streamlit/config.toml, and restore it afterwards (options are
    process-wide)."""
    previous = config.get_option("server.address")
    config.set_option("server.address", "127.0.0.1")
    yield
    config.set_option("server.address", previous)


@pytest.fixture
def no_shutdown(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    calls: list[bool] = []
    monkeypatch.setattr(guard, "shut_down", lambda: calls.append(True))
    return calls


def test_views_cover_every_section() -> None:
    assert [view.title for view in VIEWS] == ["Search", "Timeline", "Threads", "Review", "Q&A"]
    assert len({view.url_path for view in VIEWS}) == len(VIEWS)
    for view in VIEWS:
        assert (VIEWS_DIR / view.script).is_file()


def test_default_page_is_search(server_address: None, no_shutdown: list[bool]) -> None:
    at = AppTest.from_file(str(APP)).run()
    assert not at.exception
    assert [title.value for title in at.title] == ["Search"]
    assert "STORY-4.9" in at.info[0].value
    assert not no_shutdown


@pytest.mark.parametrize("view", VIEWS, ids=[view.url_path for view in VIEWS])
def test_navigation_resolves(view, server_address: None, no_shutdown: list[bool]) -> None:
    at = AppTest.from_file(str(APP)).run()
    # switch_page fails for a script that is not a page of the app's navigation.
    at.switch_page(f"views/{view.script}").run()
    assert not at.exception
    assert [title.value for title in at.title] == [view.title]
    assert at.info[0].value.startswith("Not built yet: STORY-")


@pytest.mark.parametrize("address", ["0.0.0.0", "::", "172.21.0.3", None])
def test_guard_refuses_non_loopback_address(
    address: str | None, server_address: None, no_shutdown: list[bool]
) -> None:
    config.set_option("server.address", address)
    at = AppTest.from_file(str(APP)).run()
    assert no_shutdown == [True]
    assert not at.title, "no page content may be served"
    assert "shutting down" in at.error[0].value
