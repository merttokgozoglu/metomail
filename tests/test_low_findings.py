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
