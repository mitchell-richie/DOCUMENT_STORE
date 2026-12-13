"""Last line of the local-binding rule (STORY-12.3), checked on every page run.

The launcher makes a non-loopback address impossible through the supported
start command. This catches the other routes, such as
`streamlit run app.py --server.address 0.0.0.0`: the app shows nothing but an
error, logs it, and shuts the server down.
"""

from __future__ import annotations

import logging
import os
import signal

import streamlit as st

from document_store.web.options import LOOPBACK_ADDRESS

log = logging.getLogger(__name__)


def shut_down() -> None:
    """Stop the server the way Ctrl+C does; Streamlit's signal handler closes it."""
    os.kill(os.getpid(), signal.SIGTERM)


def enforce_local_binding() -> None:
    """Stop the page run, and the server, unless it listens on 127.0.0.1 only."""
    address = st.get_option("server.address")
    if address == LOOPBACK_ADDRESS:
        return
    log.error(
        "server.address is %r, not %s; refusing to serve and shutting down. "
        "Start the application with: uv run document-store-web",
        address,
        LOOPBACK_ADDRESS,
    )
    st.error(
        f"This server is listening on {address or 'every interface'!r}, not "
        f"{LOOPBACK_ADDRESS}, so it may be reachable from the network. It is shutting "
        "down. Start the application with `uv run document-store-web`."
    )
    shut_down()
    st.stop()
