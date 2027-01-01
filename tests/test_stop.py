"""The server stops when it is told to, though pages are open and mail syncs.

An open page listens to /api/sync/stream, which never ended by itself. uvicorn
waited for it, the shutdown code never ran, and Docker killed the server and
mbsync after its timeout (live, 2027-01-01).
"""

from __future__ import annotations

import http.client
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from metomail.accounts import Account, Accounts, Server
from metomail.settings import Settings
from metomail.store import Store

pytestmark = pytest.mark.skipif(not shutil.which("notmuch"), reason="needs notmuch")

# Syncs for ten minutes unless it is told to end, and says how it ended.
MBSYNC = """#!{python}
import pathlib, signal, sys, time
if "--version" in sys.argv:
    sys.exit(print("isync 1.5.1"))
here = pathlib.Path(__file__).parent
def ended(*_):
    (here / "ended").touch()
    sys.exit(1)
signal.signal(signal.SIGTERM, ended)
(here / "runs").touch()
time.sleep(600)
"""


def _wait(until: Callable[[], bool], seconds: float = 20) -> None:
    deadline = time.monotonic() + seconds
    while not until():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.05)


@pytest.fixture
def server(tmp_path: Path) -> Iterator[Callable[..., tuple[subprocess.Popen[str], int]]]:
    started: list[subprocess.Popen[str]] = []

    def start(grace: int = 8) -> tuple[subprocess.Popen[str], int]:
        settings = Settings(data_dir=tmp_path / "data")
        settings.ensure_dirs()
        store = Store(settings.db_path)
        imap = Server("127.0.0.1", 1, "none", "a")
        Accounts(store, settings).save(
            Account(id="a", email="a@example.com", imap=imap, roles={"inbox": "INBOX"}, prefix=""),
            imap_password="pw",
        )
        store.close()
        fake = tmp_path / "bin" / "mbsync"
        fake.parent.mkdir()
        fake.write_text(MBSYNC.format(python=sys.executable))
        fake.chmod(0o755)
        with socket.create_server(("127.0.0.1", 0)) as free:
            port = free.getsockname()[1]
        code = (
            f"from metomail import cli; cli.GRACE = {grace}; raise SystemExit(cli.main(['serve']))"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", code],
            env={
                **os.environ,
                "PATH": f"{fake.parent}:{os.environ['PATH']}",
                "METOMAIL_DATA_DIR": str(tmp_path / "data"),
                "METOMAIL_HOST": "127.0.0.1",
                "METOMAIL_PORT": str(port),
                "METOMAIL_AUTH": "false",
            },
            stderr=subprocess.PIPE,
            text=True,
        )
        started.append(proc)
        _wait((fake.parent / "runs").exists)
        return proc, port

    yield start
    for proc in started:
        proc.kill()
        proc.communicate()


def _stops(proc: subprocess.Popen[str], tmp_path: Path, within: float) -> None:
    began = time.monotonic()
    proc.send_signal(signal.SIGTERM)
    _, log = proc.communicate(timeout=30)
    assert time.monotonic() - began < within, log
    assert proc.returncode == -signal.SIGTERM, log  # 143 in a shell, not 137
    assert "Application shutdown complete" in log  # AppContext.stop has run
    assert (tmp_path / "bin" / "ended").exists()  # mbsync was asked, not killed


def test_it_stops_at_once_with_a_page_open_and_mbsync_running(
    server: Callable[..., tuple[subprocess.Popen[str], int]], tmp_path: Path
) -> None:
    proc, port = server()
    page = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    page.request("GET", "/api/sync/stream")
    stream = page.getresponse()
    assert stream.readline() == b"event: sync\n"
    _stops(proc, tmp_path, within=5)
    page.close()


def test_a_request_that_never_ends_does_not_keep_it(
    server: Callable[..., tuple[subprocess.Popen[str], int]], tmp_path: Path
) -> None:
    proc, port = server(grace=1)
    with socket.create_connection(("127.0.0.1", port)) as stuck:
        stuck.sendall(
            b"POST /api/auth/login HTTP/1.1\r\nHost: 127.0.0.1\r\nOrigin: http://127.0.0.1\r\n"
            b"Content-Type: application/json\r\nContent-Length: 99\r\n\r\n{"
        )
        time.sleep(0.5)
        _stops(proc, tmp_path, within=5)
