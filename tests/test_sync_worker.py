from __future__ import annotations

import shutil
import subprocess
import time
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


def test_mail_is_indexed_while_mbsync_is_still_downloading(
    monkeypatch: pytest.MonkeyPatch, worker: sync.AccountWorker
) -> None:
    # isync prints its "Near: +N" counter only to a terminal; through a pipe it
    # comes once, in the summary at the very end. A first download of a large
    # mailbox runs for hours, and the inbox must fill in as it goes (live,
    # 2026-12-21: 27,000 messages on disk, none in the index, after 90 minutes).
    monkeypatch.setattr(worker, "INDEX_EVERY", 0.05)
    nm = worker.svc.nm
    seen: list[tuple[int, int]] = []

    def fake_run(config, group, on_event, timeout=0, ops=(), on_start=None):
        if seen:  # the second pass finds nothing new
            on_event(mbsync.parse_line("Channels: 1    Boxes: 1    Far: +0 *0 #0 -0    Near: +0"))
            return 0
        cur = nm.mail_dir / "INBOX" / "cur"
        cur.mkdir(parents=True, exist_ok=True)
        for d in ("new", "tmp"):
            (cur.parent / d).mkdir(exist_ok=True)
        (cur / "1.x:2,S").write_bytes(
            b"From: s@example.test\nSubject: hi\nMessage-ID: <early@example.test>\n\nbody\n"
        )
        on_event(mbsync.parse_line("Synchronizing..."))
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not nm.count("tag:inbox"):
            time.sleep(0.02)
        seen.append((nm.count("tag:inbox"), worker.status.pulled))
        on_event(mbsync.parse_line("Channels: 1    Boxes: 1    Far: +0 *0 #0 -0    Near: +1"))
        return 0

    monkeypatch.setattr(mbsync, "run", fake_run)
    worker.sync()
    assert seen[0] == (1, 1)  # in the inbox, and counted, before mbsync finished
    assert worker.status.state == "idle"
    assert worker.status.pulled == 1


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
