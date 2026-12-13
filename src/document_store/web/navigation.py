"""The application's pages, in navigation order (STORY-12.1).

Each page is a script in views/. Page icons are deliberately not used: a
Material icon as the page icon makes the browser fetch it from
fonts.gstatic.com.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import streamlit as st

VIEWS_DIR = Path(__file__).resolve().parent / "views"


@dataclass(frozen=True)
class View:
    title: str
    url_path: str
    script: str


VIEWS: tuple[View, ...] = (
    View("Search", "search", "search.py"),
    View("Timeline", "timeline", "timeline.py"),
    View("Threads", "threads", "threads.py"),
    View("Review", "review", "review.py"),
    View("Q&A", "qa", "qa.py"),
)


def pages() -> list[st.Page]:
    """Streamlit pages for VIEWS. The first is the default page, served at /."""
    return [
        st.Page(VIEWS_DIR / view.script, title=view.title, url_path=view.url_path, default=i == 0)
        for i, view in enumerate(VIEWS)
    ]
