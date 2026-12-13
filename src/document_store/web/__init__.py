"""Local web application (EPIC-12): a Streamlit app bound to 127.0.0.1.

Start it with `uv run document-store-web`. See launcher.py for how the bind
address is enforced, and options.py for the settings that keep the app local.

Pages call the service modules (search, ingest, ...) in-process; there is no
separate API server.
"""
