"""Streamlit settings that keep the web application local (STORY-12.3).

LOCKED_OPTIONS is the single source of these values. The launcher passes them
to Streamlit as command-line options, which take precedence over config files
and environment variables, and refuses to start if a STREAMLIT_* environment
variable asks for something different. `.streamlit/config.toml` repeats them
so that a direct `streamlit run` from the project directory (and AppTest) gets
the same settings; a test checks that the two agree.

These are safety settings, not tunables: changing one is a code change.
"""

from __future__ import annotations

LOOPBACK_ADDRESS = "127.0.0.1"
DEFAULT_PORT = 8501

# Environment variable through which the launcher tells the app which
# configuration file to load.
CONFIG_ENV = "DOCUMENT_STORE_CONFIG"

LOCKED_OPTIONS: dict[str, object] = {
    # Listen on the loopback interface only. Streamlit's default is every
    # interface, which on llm_net would expose the app to other containers.
    "server.address": LOOPBACK_ADDRESS,
    # Reject WebSocket connections whose Host header is not local, against
    # DNS rebinding from a web page open in the same browser.
    "server.allowedHosts": ["localhost", LOOPBACK_ADDRESS],
    "server.enableCORS": True,
    "server.enableXsrfProtection": True,
    # No HTTP endpoint for driving the app from outside a browser.
    "server.enableAgentApi": False,
    # No browser to open in the devcontainer, and no first-run email prompt
    # (the address is sent to Streamlit).
    "server.headless": True,
    "server.showEmailPrompt": False,
    # No usage statistics sent from the browser.
    "browser.gatherUsageStats": False,
    # The URL printed at startup. Set explicitly so Streamlit does not look
    # up the machine's external IP address to print one.
    "browser.serverAddress": "localhost",
    # No parent frame (by default some streamlit.io sites) may control the
    # app through postMessage.
    "client.allowedOrigins": [],
    # No "search Google / ask ChatGPT" links carrying error text.
    "client.showErrorLinks": False,
    # Hide the Deploy button and other developer menu items that link out.
    "client.toolbarMode": "minimal",
}


def env_var_name(option: str) -> str:
    """The environment variable Streamlit reads for an option: server.enableCORS ->
    STREAMLIT_SERVER_ENABLE_CORS. Uses Streamlit's own conversion."""
    from streamlit.string_util import to_snake_case

    return f"STREAMLIT_{to_snake_case(option.replace('.', '_')).upper()}"
