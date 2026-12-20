"""How the queue of server changes treats failures.

From the robustness audit (2026-12-07): a network failure in the middle of a
change counted against it (one outage, every queued change one attempt
closer to being dropped), imaplib's abort escaped and stopped every sync
before mbsync ran, a dropped Sent copy was lost, and a large upload timed out
however fast it was going.
"""

from __future__ import annotations

import imaplib
import shutil
from pathlib import Path
from typing import Any, ClassVar

import pytest

from metomail import actions, imap, mbsync, smtp, sync
from metomail.accounts import Account, Accounts, Server
from metomail.maildir import write_notmuch_config
from metomail.service import AccountService
from metomail.settings import Settings
from metomail.store import Store


def _service(tmp_path: Path) -> AccountService:
    settings = Settings(data_dir=tmp_path / "data")
    settings.ensure_dirs()
    store = Store(settings.db_path)
    accounts = Accounts(store, settings)
    acct = accounts.save(
        Account(
            id="a",
            email="me@example.com",
            imap=Server("imap.example.com", 993, "ssl", "me"),
            roles={"inbox": "INBOX", "archive": "Archive", "sent": "Sent"},
        ),
        imap_password="pw",
    )
    write_notmuch_config(acct, accounts)
    return AccountService(acct, accounts, store)


class Client:
    """A WriteClient whose operations fail with ``error`` while it is set."""

    error: BaseException | None = None
    made = 0
    done: ClassVar[list[str]] = []

    def __init__(self, *a: Any, **kw: Any) -> None:
        type(self).made += 1
        self.uids: dict[str, Any] = {}

    def ensure(self, folder: str) -> None:
        pass

    def _act(self, what: str) -> str:
        if type(self).error is not None:
            raise type(self).error
        type(self).done.append(what)
        return imap.Outcome.DONE

    def move(self, sources: list[str], mid: str, dest: str) -> str:
        return self._act(f"move {mid}")

    def append(
        self,
        folder: str,
        raw: bytes,
        flags: str = "(\\Seen)",
        date: float | None = None,
        same_size: bool = False,
    ) -> None:
        self._act("append")

    def close(self) -> None:
        pass


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> type[Client]:
    Client.error, Client.made, Client.done = None, 0, []
    monkeypatch.setattr(actions, "WriteClient", Client)
    return Client


def _moves(svc: AccountService, n: int) -> None:
    for i in range(n):
        svc.store.enqueue_op(
            "a", "move", {"ids": [f"m{i}@x"], "sources": ["INBOX"], "dest": "Archive"}
        )


@pytest.mark.parametrize(
    "error",
    [
        TimeoutError("timed out"),
        ConnectionResetError("reset"),
        imaplib.IMAP4.abort("command: UID => socket error: EOF"),
    ],
)
def test_a_network_failure_mid_change_costs_no_attempt(
    tmp_path: Path, client: type[Client], error: BaseException
) -> None:
    svc = _service(tmp_path)
    _moves(svc, 3)
    client.error = error
    for _ in range(actions.MAX_ATTEMPTS + 1):
        assert actions.run_pending(svc) == (0, 0)
    assert [op["attempts"] for op in svc.store.pending_ops("a")] == [0, 0, 0]
    client.error = None
    assert actions.run_pending(svc) == (3, 0)
    assert client.done == ["move m0@x", "move m1@x", "move m2@x"]


def test_a_server_refusal_counts_against_that_change_only_and_reconnects(
    tmp_path: Path, client: type[Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = _service(tmp_path)
    _moves(svc, 2)
    real = Client.move

    def refuse_first(self: Client, sources: list[str], mid: str, dest: str) -> str:
        if mid == "m0@x":
            raise imaplib.IMAP4.error("UID MOVE => NO [CANNOT] folder is read-only")
        return real(self, sources, mid, dest)

    monkeypatch.setattr(Client, "move", refuse_first)
    assert actions.run_pending(svc) == (1, 1)
    assert [op["attempts"] for op in svc.store.pending_ops("a")] == [1]
    assert client.made == 2  # a fresh connection after the refused command


@pytest.mark.skipif(not shutil.which("notmuch"), reason="needs notmuch")
def test_imaplib_abort_does_not_stop_the_sync(
    tmp_path: Path, client: type[Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = _service(tmp_path)
    _moves(svc, 1)
    client.error = imaplib.IMAP4.abort("socket error: EOF")
    ran: list[str] = []
    monkeypatch.setattr(mbsync, "run", lambda *a, **kw: ran.append("mbsync") or 0)
    worker = sync.AccountWorker(svc, interval=0)
    worker.sync()
    assert worker.status.error_kind != "bug", worker.status
    assert ran == ["mbsync"]
    assert [op["attempts"] for op in svc.store.pending_ops("a")] == [0]


def test_a_sent_copy_the_server_keeps_refusing_is_kept(
    tmp_path: Path, client: type[Client]
) -> None:
    svc = _service(tmp_path)
    actions.Actions(svc).queue_append("sent", b"Subject: hi\r\n\r\nbody\r\n")
    client.error = imap.ImapError("over quota", "protocol")
    for _ in range(actions.MAX_ATTEMPTS):
        actions.run_pending(svc)
    assert svc.store.pending_ops("a") == []
    outbox = svc.accounts.dir("a") / "outbox"
    kept = list((outbox / "failed").iterdir())
    assert len(kept) == 1 and kept[0].read_bytes().endswith(b"body\r\n")


class _Sock:
    def __init__(self) -> None:
        self.timeouts: list[float | None] = [20.0]

    def gettimeout(self) -> float | None:
        return self.timeouts[-1]

    def settimeout(self, value: float | None) -> None:
        self.timeouts.append(value)


def test_large_uploads_get_time_in_proportion_to_their_size() -> None:
    sock = _Sock()
    assert imap.upload_timeout(25 * 1024 * 1024) >= 400
    assert imap.upload_timeout(10_000) == imap.TIMEOUT
    with imap.socket_timeout(sock, imap.upload_timeout(25 * 1024 * 1024)):
        assert sock.gettimeout() == imap.upload_timeout(25 * 1024 * 1024)
    assert sock.gettimeout() == 20.0
    assert smtp.upload_timeout is imap.upload_timeout


def test_the_log_says_which_kinds_were_applied(
    tmp_path: Path, client: type[Client], caplog: pytest.LogCaptureFixture
) -> None:
    """Only the kinds and counts: proof a path ran against the real server,
    with nothing about the messages."""
    svc = _service(tmp_path)
    _moves(svc, 2)
    svc.store.enqueue_op("a", "gmail_archive", {"ids": []})
    with caplog.at_level("INFO", logger="metomail.actions"):
        assert actions.run_pending(svc) == (3, 0)
    lines = [r.getMessage() for r in caplog.records if "applied" in r.getMessage()]
    assert lines == ["a: applied 3 queued changes (gmail_archive 1, move 2), 0 failed"]
    assert "m0@x" not in caplog.text
