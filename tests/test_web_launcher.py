"""The launcher: one-command start (STORY-12.1) and local-only binding (STORY-12.3).

The end-to-end tests start the real server in a subprocess and check, from
outside it, that it answers on 127.0.0.1 and nowhere else.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from document_store.db.connection import connect
from document_store.db.migrate import migrate
from document_store.web import launcher
from document_store.web.options import CONFIG_ENV, LOCKED_OPTIONS

STARTUP_TIMEOUT = 30.0
PROC_NET = Path("/proc/net/tcp")


# --- Unit tests -------------------------------------------------------------


def test_unknown_options_are_rejected(capsys: pytest.CaptureFixture[str]) -> None:
    """A Streamlit flag cannot be slipped through the launcher."""
    for stray in (["--server.address", "0.0.0.0"], ["--server.port=80"], ["app.py"]):
        with pytest.raises(SystemExit) as exc:
            launcher.main(stray)
        assert exc.value.code == 2
    assert "unrecognized arguments" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("STREAMLIT_SERVER_ADDRESS", "0.0.0.0"),
        ("STREAMLIT_SERVER_ADDRESS", ""),
        ("STREAMLIT_BROWSER_GATHER_USAGE_STATS", "true"),
        ("STREAMLIT_SERVER_ENABLE_CORS", "false"),
        ("STREAMLIT_SERVER_ALLOWED_HOSTS", "*"),
    ],
)
def test_conflicting_environment_is_refused(name: str, value: str) -> None:
    with pytest.raises(launcher.LaunchRefused, match=name):
        launcher.check_environment({name: value})


def test_matching_environment_is_accepted() -> None:
    launcher.check_environment(
        {
            "STREAMLIT_SERVER_ADDRESS": "127.0.0.1",
            "STREAMLIT_BROWSER_GATHER_USAGE_STATS": "False",
            "STREAMLIT_SERVER_ALLOWED_HOSTS": "localhost 127.0.0.1",
            "STREAMLIT_SERVER_PORT": "9000",  # not locked; --port decides
        }
    )


def test_flag_options_include_every_locked_option() -> None:
    options = launcher.flag_options(8600)
    assert options["server.address"] == "127.0.0.1"
    assert options["server.port"] == 8600
    assert LOCKED_OPTIONS.items() <= options.items()


def test_resolved_option_mismatch_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    from streamlit import config

    monkeypatch.setattr(config, "get_option", lambda name: "0.0.0.0")
    with pytest.raises(launcher.LaunchRefused, match="server.address"):
        launcher.verify_resolved_options({"server.address": "127.0.0.1"})


def test_external_ip_lookup_is_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """A WebSocket from an unknown origin must not trigger a lookup at checkip.amazonaws.com."""
    from streamlit import net_util
    from streamlit.web.server import server_util

    monkeypatch.setattr(net_util, "get_external_ip", net_util.get_external_ip)
    requested: list[str] = []
    monkeypatch.setattr(
        net_util, "_make_blocking_http_get", lambda url, timeout=5: requested.append(url)
    )
    launcher.disable_external_ip_lookup()
    assert not server_util.is_url_from_allowed_origins("http://unknown.example")
    assert requested == []


def test_missing_config_is_a_configuration_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = launcher.main(["--config", str(tmp_path / "missing.toml")])
    assert code == launcher.EXIT_CONFIG_ERROR
    assert "configuration error" in capsys.readouterr().err


def test_missing_database_is_a_configuration_error(
    config_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = launcher.main(["--config", str(config_file)])
    assert code == launcher.EXIT_CONFIG_ERROR
    assert "database not found" in capsys.readouterr().err
    assert not (config_file.parent / "case.sqlite").exists()


# --- End to end -------------------------------------------------------------


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _non_loopback_ipv4() -> list[str]:
    """This machine's IPv4 addresses on other interfaces, as other hosts reach it."""
    found: set[str] = set()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        try:
            sock.connect(("192.0.2.1", 9))  # UDP connect sends nothing
            found.add(sock.getsockname()[0])
        except OSError:
            pass
    try:
        found.update(socket.gethostbyname_ex(socket.gethostname())[2])
    except OSError:
        pass
    return sorted(a for a in found if not a.startswith("127.") and a != "0.0.0.0")


def _listening_addresses(port: int) -> list[str]:
    """Local addresses with a listening TCP socket on the port, from /proc/net."""
    addresses = []
    for table in (PROC_NET, Path("/proc/net/tcp6")):
        if not table.exists():
            continue
        for line in table.read_text().splitlines()[1:]:
            fields = line.split()
            local, state = fields[1], fields[3]
            address, hex_port = local.rsplit(":", 1)
            if state == "0A" and int(hex_port, 16) == port:  # 0A = LISTEN
                addresses.append(address)
    return addresses


@pytest.fixture
def web_project(config_file: Path) -> Path:
    """A project with a config file and a migrated database."""
    conn = connect(config_file.parent / "case.sqlite")
    migrate(conn)
    conn.close()
    return config_file.parent


def _launch(project: Path, port: int, **env: str) -> subprocess.Popen[str]:
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("STREAMLIT_") and key != CONFIG_ENV
    }
    # A home directory whose global Streamlit config asks for the opposite of
    # every safety setting: the launcher's options must win.
    home = project / "home"
    (home / ".streamlit").mkdir(parents=True, exist_ok=True)
    (home / ".streamlit" / "config.toml").write_text(
        '[server]\naddress = "0.0.0.0"\n[browser]\ngatherUsageStats = true\n',
        encoding="utf-8",
    )
    environment.update(HOME=str(home), LLM_GATEWAY_KEY="test-key", **env)
    return subprocess.Popen(
        [
            sys.executable, "-m", "document_store.web.launcher",
            "--config", str(project / "config.toml"), "--port", str(port),
        ],
        cwd=project,  # outside the repository: no project .streamlit/config.toml
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


@pytest.fixture
def running_app(web_project: Path) -> Iterator[int]:
    port = _free_port()
    proc = _launch(web_project, port)
    try:
        deadline = time.monotonic() + STARTUP_TIMEOUT
        while True:
            if proc.poll() is not None:
                pytest.fail(f"launcher exited with {proc.returncode}:\n{proc.stdout.read()}")
            try:
                if httpx.get(f"http://127.0.0.1:{port}/_stcore/health", timeout=1).text == "ok":
                    break
            except httpx.TransportError:
                pass
            if time.monotonic() > deadline:
                pytest.fail("web application did not start")
            time.sleep(0.2)
        yield port
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


@pytest.mark.integration
def test_application_starts_and_serves_pages(running_app: int) -> None:
    for path in ("/", "/timeline", "/threads", "/review", "/qa"):
        response = httpx.get(f"http://127.0.0.1:{running_app}{path}", timeout=5)
        assert response.status_code == 200
        assert "<html" in response.text.lower()


@pytest.mark.integration
@pytest.mark.skipif(not PROC_NET.exists(), reason="needs /proc/net (Linux)")
def test_server_listens_on_loopback_only(running_app: int) -> None:
    assert _listening_addresses(running_app) == ["0100007F"]  # 127.0.0.1


@pytest.mark.integration
def test_server_unreachable_from_another_host(running_app: int) -> None:
    """STORY-12.3: the app cannot be reached through any non-loopback address.

    Another host on the network (for a devcontainer, another container on
    llm_net) can only connect to this machine through such an address.
    """
    addresses = _non_loopback_ipv4()
    if not addresses:
        pytest.skip("no non-loopback interface")
    for address in addresses:
        with pytest.raises(OSError), socket.create_connection(
            (address, running_app), timeout=2
        ):
            pass


@pytest.mark.integration
def test_environment_override_fails_loudly(web_project: Path) -> None:
    port = _free_port()
    proc = _launch(web_project, port, STREAMLIT_SERVER_ADDRESS="0.0.0.0")
    output, _ = proc.communicate(timeout=STARTUP_TIMEOUT)
    assert proc.returncode == launcher.EXIT_CONFIG_ERROR
    assert "refusing to start" in output
    assert "STREAMLIT_SERVER_ADDRESS" in output
