"""Low-severity findings of the robustness audit (2026-12-07)."""

from __future__ import annotations

import errno
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from metomail import actions
from metomail.accounts import Account, Accounts, Server
from metomail.context import AppContext
from metomail.notmuch import Notmuch, NotmuchError
from metomail.service import AccountService
from metomail.settings import Settings
from metomail.store import Store


def _svc(tmp_path: Path) -> AccountService:
    settings = Settings(data_dir=tmp_path / "data")
    settings.ensure_dirs()
    store = Store(settings.db_path)
    accounts = Accounts(store, settings)
    acct = accounts.save(
        Account(
            id="a",
            email="a@x.test",
            imap=Server("imap.x.test", 993, "ssl", "a"),
            roles={"inbox": "INBOX", "sent": "Sent"},
        ),
        imap_password="pw",
    )
    return AccountService(acct, accounts, store)


def test_a_full_disk_leaves_no_partial_spool_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = _svc(tmp_path)

    def full(fd: int) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(actions.os, "fsync", full)
    with pytest.raises(OSError):
        actions.Actions(svc).queue_append("sent", b"Subject: x\r\n\r\n" + b"y" * 10_000)
    outbox = svc.accounts.dir("a") / "outbox"
    assert list(outbox.iterdir()) == []
    assert svc.store.pending_ops("a") == []


def test_leftovers_of_a_deletion_are_cleaned_up_at_start(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path / "data", sync_interval=0)
    settings.ensure_dirs()
    orphan = settings.accounts_dir / "gone"
    orphan.mkdir()
    for name in ("imap-password", "smtp-password", "oauth.json", "oauth-token.json", "mbsyncrc"):
        (orphan / name).write_text("secret")
    doomed = settings.accounts_dir / ".deleting-old-123"
    (doomed / "deep").mkdir(parents=True)
    doomed_mail = settings.mail_root / ".deleting-old-456"
    doomed_mail.mkdir(parents=True)
    kept_mail = settings.mail_root / "gone"
    kept_mail.mkdir()
    ctx = AppContext(settings, start_sync=False)
    ctx.start()
    assert sorted(p.name for p in orphan.iterdir()) == ["mbsyncrc"]  # secrets gone
    assert not doomed.exists() and not doomed_mail.exists()
    assert kept_mail.exists()  # mail is never removed by guessing
    ctx.stop()


def test_the_sync_stream_ends_after_sign_out(
    app_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from metomail.api import accounts as accounts_api

    monkeypatch.setattr(accounts_api, "SESSION_CHECK_EVERY", 1)
    ended = threading.Event()

    def listen() -> None:
        with app_client.stream("GET", "/api/sync/stream") as r:
            for _ in r.iter_lines():
                pass
        ended.set()

    t = threading.Thread(target=listen, daemon=True)
    t.start()
    time.sleep(1.5)
    assert not ended.is_set()
    app_client.post("/api/auth/logout")
    assert ended.wait(10), "the stream kept going after sign-out"


def test_background_thread_counts_are_bounded(tmp_path: Path) -> None:
    """Every list load of a big mailbox started another slow notmuch count, with
    no limit; now one per query and BACKGROUND_COUNTS at once."""
    from metomail import service

    svc = _svc(tmp_path)
    release = threading.Event()
    lock = threading.Lock()
    running = {"now": 0, "most": 0, "started": 0}

    class SlowCounts:
        def count(self, query: str, threads: bool = False, include_excluded: bool = False) -> int:
            if not threads:
                return 5_000  # big enough to count threads in the background
            with lock:
                running["now"] += 1
                running["started"] += 1
                running["most"] = max(running["most"], running["now"])
            release.wait(5)
            with lock:
                running["now"] -= 1
            return 1_234

    svc.nm = SlowCounts()  # type: ignore[assignment]
    for _ in range(20):
        for q in ("tag:inbox", "tag:a", "tag:b", "tag:c"):
            assert svc._count_threads(q, False) == (5_000, False)
    time.sleep(0.2)
    assert running["started"] == service.BACKGROUND_COUNTS
    assert running["most"] <= service.BACKGROUND_COUNTS
    release.set()
    deadline = time.monotonic() + 5
    while svc._counting and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not svc._counting
    assert svc._count_threads("tag:inbox", False) == (1_234, True)  # cached for next time


@pytest.mark.parametrize(
    "ends",
    [
        "kill -ABRT $$",  # what Xapian's DatabaseModifiedError does to it
        "echo 'The revision being read has been discarded' >&2; exit 1",
        "echo 'Internal error: Thread 01 has no toplevel messages.' >&2; exit 1",
        "echo 'Internal error: Thread seed message 7 does not exist' >&2; exit 1",
    ],
)
def test_a_read_that_the_index_overtook_is_done_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ends: str
) -> None:
    """Half an answer was a 500 for the web UI, and ended an import."""
    script = tmp_path / "bin" / "notmuch"
    script.parent.mkdir()
    script.write_text(
        f"""#!/bin/sh
echo . >> {tmp_path}/calls
if [ $(wc -l < {tmp_path}/calls) -lt 3 ]; then echo '["a",'; {ends}; fi
[ "$2" = --broken ] && {{ echo no; exit 1; }}
echo '["a", "b"]'
"""
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", str(script.parent), prepend=":")
    nm = Notmuch(tmp_path / "config", tmp_path / "mail")
    assert nm.json("search", "x") == ["a", "b"]
    calls = (tmp_path / "calls").read_text().count(".")
    assert calls == 3
    with pytest.raises(NotmuchError):  # any other failure is not worth a second try
        nm.run("search", "--broken", check=True)
    assert (tmp_path / "calls").read_text().count(".") == calls + 1
