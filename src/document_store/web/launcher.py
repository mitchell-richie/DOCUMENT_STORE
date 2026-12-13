"""Start the web application: uv run document-store-web [--config PATH] [--port N]

The server listens on 127.0.0.1 only (STORY-12.3). This is enforced here
rather than left to configuration:

- Only --config and --port are accepted, so a stray --server.address is an
  error, not an override.
- The locked options (options.LOCKED_OPTIONS) are passed to Streamlit as
  command-line options, which outrank config files and environment variables.
- A STREAMLIT_* environment variable that asks for a different value for a
  locked option stops the launch with an error instead of being ignored.
- After Streamlit has read its configuration, every locked option is checked
  again before the server starts.

The app itself (app.py) also refuses to serve if it finds itself started on a
non-loopback address by some other route, such as a direct `streamlit run`.

Exit codes: 0 after a normal shutdown, 2 for a configuration error or a
refused launch.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from collections.abc import Mapping
from pathlib import Path

from document_store.config import DEFAULT_CONFIG_PATH, ConfigError, load_settings
from document_store.logs import configure_console
from document_store.web.options import (
    CONFIG_ENV,
    DEFAULT_PORT,
    LOCKED_OPTIONS,
    env_var_name,
)

log = logging.getLogger(__name__)

EXIT_OK = 0
EXIT_CONFIG_ERROR = 2

APP_SCRIPT = Path(__file__).resolve().parent / "app.py"


class LaunchRefused(Exception):
    """The launch would not be local-only, or could not be checked. str() is safe to show."""


def _port(value: str) -> int:
    number = int(value)
    if not 1 <= number <= 65535:
        raise argparse.ArgumentTypeError("must be between 1 and 65535")
    return number


def _env_value_matches(value: str, expected: object) -> bool:
    if isinstance(expected, bool):
        return value.strip().lower() == str(expected).lower()
    if isinstance(expected, list):
        return value.replace(",", " ").split() == expected
    return value.strip() == str(expected)


def check_environment(environ: Mapping[str, str]) -> None:
    """Refuse STREAMLIT_* variables that ask for a different value of a locked option.

    Raises:
        LaunchRefused: naming the variable and the value the launcher requires.
    """
    for option, expected in LOCKED_OPTIONS.items():
        name = env_var_name(option)
        value = environ.get(name)
        if value is not None and not _env_value_matches(value, expected):
            raise LaunchRefused(
                f"{name} is set to {value!r}, but {option} is fixed at {expected!r} "
                "for this application; unset the variable"
            )


def flag_options(port: int) -> dict[str, object]:
    """The Streamlit options the launcher passes as command-line options."""
    return {**LOCKED_OPTIONS, "server.port": port}


def disable_external_ip_lookup() -> None:
    """Stop Streamlit from asking checkip.amazonaws.com for this machine's address.

    Streamlit calls it for the startup banner (already avoided by setting
    browser.serverAddress) and when a WebSocket arrives from an origin it does
    not recognise. No setting turns the second off, so the lookup is replaced
    with one that finds nothing; Streamlit treats that as a failed lookup and
    refuses the origin.
    """
    from streamlit import net_util

    def no_external_ip() -> None:
        return None

    net_util.get_external_ip = no_external_ip


def verify_resolved_options(expected: Mapping[str, object]) -> None:
    """Check Streamlit's resolved configuration against the options passed.

    Raises:
        LaunchRefused: for the first option whose resolved value differs.
    """
    from streamlit import config

    for option, value in expected.items():
        actual = config.get_option(option)
        if actual != value:
            raise LaunchRefused(
                f"Streamlit resolved {option} to {actual!r}, expected {value!r}; not starting"
            )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="document-store-web",
        description="Start the local web application on 127.0.0.1.",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help=f"configuration file (default: {DEFAULT_CONFIG_PATH})",
    )
    parser.add_argument(
        "--port", type=_port, default=DEFAULT_PORT, help=f"port (default: {DEFAULT_PORT})"
    )
    args = parser.parse_args(argv)

    configure_console()

    try:
        check_environment(os.environ)
    except LaunchRefused as exc:
        print(f"refusing to start: {exc}", file=sys.stderr)
        return EXIT_CONFIG_ERROR

    config_path = args.config.resolve()
    try:
        settings = load_settings(config_path)
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return EXIT_CONFIG_ERROR
    if not settings.paths.database.is_file():
        print(f"database not found: {settings.paths.database}", file=sys.stderr)
        return EXIT_CONFIG_ERROR

    # Read by the app (resources.config_path) in this process.
    os.environ[CONFIG_ENV] = str(config_path)

    from streamlit import config as st_config
    from streamlit.web import bootstrap

    options = flag_options(args.port)
    disable_external_ip_lookup()
    # Streamlit looks for a script-level .streamlit/config.toml next to the
    # main script; set as `streamlit run` does, before loading options.
    st_config._main_script_path = str(APP_SCRIPT)
    bootstrap.load_config_options(flag_options=options)
    try:
        verify_resolved_options(options)
    except LaunchRefused as exc:
        print(f"refusing to start: {exc}", file=sys.stderr)
        return EXIT_CONFIG_ERROR

    log.info("starting web application on 127.0.0.1:%d", args.port)
    bootstrap.run(str(APP_SCRIPT), False, [], options)
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
