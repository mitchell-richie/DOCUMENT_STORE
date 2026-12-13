"""Streamlit entry script. Start the app with `uv run document-store-web`, not directly."""

import streamlit as st

from document_store.web import guard
from document_store.web.navigation import pages

# No page_icon: Streamlit's bundled favicon is used, so nothing is fetched.
st.set_page_config(page_title="Document Store", layout="wide")
guard.enforce_local_binding()
st.navigation(pages()).run()
