from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from metomail import mbsync, sync
from metomail.accounts import Account, Accounts, Server
from metomail.service import AccountService
from metomail.settings import Settings
from metomail.store import Store

pytestmark = pytest.mark.skipif(not shutil.which("notmuch"), reason="needs notmuch")


@pytest.fixture
def worker(tmp_path: Path) -> sync.AccountWorker:
    settings = Settings(data_dir=tmp_path / "data")
    settings.ensure_dirs()
    store = Store(settings.db_path)
    accounts = Accounts(store, settings)
    acct = accounts.save(
        Account(
            id="a",
            email="a@example.com",
            imap=Server("imap.example.com", 993, "ssl", "a"),
            roles={"inbox": "INBOX"},
        ),
        imap_password="pw",
    )
    return sync.AccountWorker(AccountService(acct, accounts, store), interval=0)


def test_queued_server_changes_run_before_mbsync(
    monkeypatch: pytest.MonkeyPatch, worker: sync.AccountWorker
) -> None:
    order: list[str] = []
    monkeypatch.setattr(sync, "run_pending", lambda svc: order.append("pending") or (0, 0))

    def fake_run(config, group, on_event, timeout=0, ops=(), on_start=None):
        order.append("mbsync")
        return 0

    monkeypatch.setattr(mbsync, "run", fake_run)
    worker.sync()
    assert order[:2] == ["pending", "mbsync"]
    assert worker.status.state == "idle"


def test_auth_failure_is_named(monkeypatch: pytest.MonkeyPatch, worker: sync.AccountWorker) -> None:
    def fake_run(config, group, on_event, timeout=0, ops=(), on_start=None):
        on_event(
            mbsync.parse_line("IMAP command 'LOGIN' returned an error: NO [AUTHENTICATIONFAILED]")
        )
        return 1

    monkeypatch.setattr(mbsync, "run", fake_run)
    worker.sync()
    assert worker.status.error_kind == "auth"


def test_unexpected_errors_do_not_leave_the_status_syncing(
    monkeypatch: pytest.MonkeyPatch, worker: sync.AccountWorker
) -> None:
    def boom(*a, **kw):
        raise ValueError("odd folder name")

    monkeypatch.setattr(mbsync, "run", boom)
    worker.sync()
    assert worker.status.state == "error"
    assert "odd folder name" in worker.status.error


def test_stop_kills_a_running_mbsync(worker: sync.AccountWorker) -> None:
    proc = subprocess.Popen(["sleep", "30"])
    worker._proc = proc
    assert worker.stop(timeout=5)
    assert proc.poll() is not None


def test_an_outage_does_not_use_up_attempts(
    monkeypatch: pytest.MonkeyPatch, worker: sync.AccountWorker
) -> None:
    from metomail import actions
    from metomail.imap import ImapError

    store = worker.svc.store
    store.enqueue_op("a", "move", {"ids": ["m@x"], "sources": ["INBOX"], "dest": "Archive"})

    def offline(*a, **kw):
        raise ImapError("Cannot connect", "network")

    monkeypatch.setattr(actions, "WriteClient", offline)
    for _ in range(actions.MAX_ATTEMPTS + 2):
        assert actions.run_pending(worker.svc) == (0, 0)
    [op] = store.pending_ops("a")
    assert op["attempts"] == 0
