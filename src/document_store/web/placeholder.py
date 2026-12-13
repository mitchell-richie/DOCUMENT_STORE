"""Stand-in content for pages not built yet. Remove a call when its story fills the page."""

from __future__ import annotations

import streamlit as st


def placeholder(title: str, story: str, summary: str) -> None:
    st.title(title)
    st.info(f"Not built yet: {story} adds this page. {summary}")
