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
        unless: str = "message-id",
    ) -> None:
        self._act("append" if unless == "message-id" else f"append unless {unless}")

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
    kept = svc.accounts.unfiled("a")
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


# --- imports in the queue ---------------------------------------------------------


def _queue_imports(svc: AccountService, n: int, dest: str = "INBOX") -> None:
    queue = actions.Actions(svc)
    for i in range(n):
        raw = b"From: a@x\n\n%d" % i
        upload = queue.spool(dest, raw, "(\\Seen)", imported=(f"sha256:{i}", "inbox"))
        svc.store.mark_imported("a", f"sha256:{i}", "inbox", f"c{i}", upload)


NEW = "append unless never"  # an imported message sent for the first time
AGAIN = "append unless same"


def _queue_move(svc: AccountService, mid: str) -> None:
    payload = {"ids": [mid], "sources": ["INBOX"], "dest": "Archive"}
    svc.store.enqueue_op("a", "move", payload)


def test_every_queued_change_is_applied_in_one_run_and_tried_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, client: type[Client]
) -> None:
    svc = _service(tmp_path)
    for i in range(5):
        _queue_move(svc, f"m{i}@x")
    read = svc.store.pending_ops
    monkeypatch.setattr(svc.store, "pending_ops", lambda a, **kw: read(a, **{"limit": 2, **kw}))
    move = client.move

    def refusing(self: Client, sources: list[str], mid: str, dest: str) -> str:
        if mid == "m1@x":
            self.done.append("refused m1@x")
            raise imap.ImapError("refused", "protocol")
        return move(self, sources, mid, dest)

    monkeypatch.setattr(client, "move", refusing)
    assert actions.run_pending(svc) == (4, 1)
    assert client.done == ["move m0@x", "refused m1@x", "move m2@x", "move m3@x", "move m4@x"]
    assert [op["attempts"] for op in read("a")] == [1]


def test_changes_go_before_an_import_also_those_made_while_it_uploads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, client: type[Client]
) -> None:
    svc = _service(tmp_path)
    _queue_imports(svc, 4)
    _queue_move(svc, "before@x")
    append = client.append

    def slow(self: Client, *a: Any, **kw: Any) -> None:
        append(self, *a, **kw)
        if self.done.count(NEW) == 2:
            _queue_move(svc, "meanwhile@x")

    monkeypatch.setattr(client, "append", slow)
    assert actions.run_pending(svc) == (6, 0)
    assert client.done == ["move before@x", NEW, NEW, "move meanwhile@x", NEW, NEW]


def test_an_import_leaves_room_for_new_mail_and_goes_on_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, client: type[Client]
) -> None:
    svc = _service(tmp_path)
    _queue_imports(svc, 3)
    now = [0.0]
    monkeypatch.setattr(actions.time, "monotonic", lambda: now[0])
    append = client.append

    def slow(self: Client, *a: Any, **kw: Any) -> None:
        append(self, *a, **kw)
        now[0] += actions.IMPORT_SECONDS * 0.6

    monkeypatch.setattr(client, "append", slow)
    worker = sync.AccountWorker(svc, interval=0)
    worker._apply_pending()
    assert client.done == [NEW, NEW]
    assert worker._wake.is_set()  # the next run follows, after mbsync had its turn
    worker._wake.clear()
    worker._apply_pending()
    assert client.done == [NEW] * 3
    assert not worker._wake.is_set()  # nothing left


def test_a_refused_import_waits_however_often_the_worker_is_woken(
    tmp_path: Path, client: type[Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = _service(tmp_path)
    _queue_imports(svc, 3)
    monkeypatch.setattr(client, "error", imap.ImapError("[CANNOT] name too long", "protocol"))
    worker = sync.AccountWorker(svc, interval=0)
    for _ in range(4):  # the user archives four messages
        worker._apply_pending()
    assert [op["attempts"] for op in svc.store.pending_ops("a")] == [1, 1, 1]
    assert not worker._wake.is_set()
    assert svc.store.import_error("a") == "[CANNOT] name too long"
    # Later it is tried again, now asking whether the server has it after all.
    svc.store.execute("UPDATE pending_ops SET tried = tried - ?", (actions.RETRY_SECONDS + 1,))
    client.error = None
    worker._apply_pending()
    assert client.done == [AGAIN] * 3 and not svc.store.pending_ops("a")


@pytest.mark.parametrize(
    "error",
    [
        imap.ImapError("The server refused to store the message: [OVERQUOTA] Mailbox is full"),
        imap.ImapError("NO [LIMIT] Too many requests, try again later", "protocol"),
        imaplib.IMAP4.error("BAD Request is throttled. Suggested Backoff Time: 92415"),
    ],
)
def test_a_server_that_takes_nothing_now_makes_the_import_wait_not_give_up(
    tmp_path: Path, client: type[Client], monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    svc = _service(tmp_path)
    _queue_imports(svc, 3)
    monkeypatch.setattr(client, "error", error)
    for _ in range(3 * actions.MAX_ATTEMPTS):
        svc.store.execute("UPDATE pending_ops SET tried = 0")
        actions.run_pending(svc)
    assert client.made <= 3 * actions.MAX_ATTEMPTS  # one connection a run
    assert [op["attempts"] for op in svc.store.pending_ops("a")] == [0, 0, 0]
    assert str(error) in svc.store.import_error("a")


def test_a_message_the_server_never_takes_is_not_taken_for_a_full_mailbox(
    tmp_path: Path, client: type[Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dovecot refuses a message over its size limit with [LIMIT], and a nearly
    full mailbox still takes the small ones."""
    svc = _service(tmp_path)
    _queue_imports(svc, 6)
    append = client.append
    said = iter(("NO [LIMIT] Mail size is larger than the maximum size", "NO [OVERQUOTA] Full"))
    refused = {b"1": next(said), b"3": next(said)}

    def picky(self: Client, folder: str, raw: bytes, *rest: Any) -> None:
        if raw[-1:] in refused:
            raise imap.ImapError(refused[raw[-1:]], "protocol")
        append(self, folder, raw, *rest)

    monkeypatch.setattr(client, "append", picky)
    assert actions.run_pending(svc) == (4, 2)
    assert [op["attempts"] for op in svc.store.pending_ops("a")] == [1, 1]
    for _ in range(2 * actions.MAX_ATTEMPTS):
        svc.store.execute("UPDATE pending_ops SET tried = 1")
        actions.run_pending(svc)
    # The full mailbox is waited for, the message that is too large given up.
    [op] = svc.store.pending_ops("a")
    assert op["payload"]["imported"][0] == "sha256:3" and len(svc.accounts.unfiled("a")) == 1


def test_what_the_server_said_before_is_forgotten_once_it_takes_mail(
    tmp_path: Path, client: type[Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = _service(tmp_path)
    _queue_imports(svc, 4)
    client.error = imap.ImapError("[OVERQUOTA] Mailbox is full", "protocol")
    assert actions.run_pending(svc) == (0, 0)
    assert "OVERQUOTA" in svc.store.import_error("a")
    client.error = None
    assert actions.run_pending(svc) == (2, 0)  # the two not tried yet
    assert svc.store.count_pending_ops("a") == 2 and svc.store.import_error("a") == ""


def test_an_imported_message_whose_file_is_gone_was_not_imported(
    tmp_path: Path, client: type[Client]
) -> None:
    svc = _service(tmp_path)
    _queue_imports(svc, 1)
    for path in (svc.accounts.dir("a") / "outbox").glob("*.eml"):
        path.unlink()
    actions.run_pending(svc)
    assert client.done == [] and svc.store.imported("a", ["sha256:0"]) == {}


def test_an_undo_waits_for_mbsync_when_only_a_uid_finds_the_message(
    tmp_path: Path, client: type[Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = _service(tmp_path)
    monkeypatch.setattr(actions, "uid_locations", lambda svc, mid: {"INBOX": (1, 7)})
    _queue_move(svc, "odd id@x")
    _queue_move(svc, "odd id@x")
    woken: list[int] = []
    assert actions.run_pending(svc, more=lambda: woken.append(1)) == (1, 0)
    assert (svc.store.count_pending_ops("a"), woken) == (1, [1])


def test_a_folder_listed_under_another_spelling_is_there() -> None:
    class Conn:
        untagged_responses: ClassVar[dict[str, Any]] = {}

        def list(self, *a: Any) -> tuple[str, list[bytes]]:
            return "OK", [b'(\\HasNoChildren) "/" "Inbox/Work"']

        def create(self, name: str) -> tuple[str, list[bytes]]:
            if "Work" in name:
                return "NO", [b"[ALREADYEXISTS] Mailbox already exists"]
            return "NO", [b"[NONEXISTENT] Parent does not exist"]

    write = object.__new__(imap.WriteClient)
    write.conn, write._known = Conn(), set()  # type: ignore[assignment]
    write.ensure("INBOX/Work")
    with pytest.raises(imap.ImapError, match="does not exist"):
        write.ensure("INBOX/Other")


def test_one_message_that_breaks_the_connection_does_not_block_the_rest(
    tmp_path: Path, client: type[Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = _service(tmp_path)
    _queue_imports(svc, 4)
    append = client.append

    def gateway(self: Client, folder: str, raw: bytes, *rest: Any) -> None:
        if raw.endswith(b"1"):
            raise ConnectionResetError("reset by peer")
        append(self, folder, raw, *rest)

    monkeypatch.setattr(client, "append", gateway)
    assert actions.run_pending(svc) == (1, 1)
    assert actions.run_pending(svc) == (2, 0)
    for _ in range(actions.MAX_ATTEMPTS - 1):
        svc.store.execute("UPDATE pending_ops SET tried = 1")
        assert actions.run_pending(svc) == (0, 1)
    assert not svc.store.pending_ops("a")
    [kept] = svc.accounts.unfiled("a")
    assert kept.read_bytes().endswith(b"1")


def test_a_refused_message_that_goes_through_later_is_refused_no_more(
    tmp_path: Path, client: type[Client]
) -> None:
    svc = _service(tmp_path)
    _queue_imports(svc, 1, "Work")
    [op] = svc.store.pending_ops("a")
    actions._fail(svc.store, svc, {**op, "attempts": actions.MAX_ATTEMPTS - 1}, "refused")
    assert len(svc.accounts.unfiled("a")) == 1
    assert svc.store.imported("a", ["sha256:0"]) == {}
    _queue_imports(svc, 1, "Work")
    assert actions.run_pending(svc) == (1, 0)
    assert svc.accounts.unfiled("a") == []


def test_an_upload_stops_when_the_account_gets_another_server(
    tmp_path: Path, client: type[Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = _service(tmp_path)
    _queue_imports(svc, 3)
    worker = sync.AccountWorker(svc, interval=0)
    append = client.append

    def switched(self: Client, *a: Any) -> None:
        append(self, *a)
        worker.svc = AccountService(svc.account, svc.accounts, svc.store)

    monkeypatch.setattr(client, "append", switched)
    worker._apply_pending()
    assert client.done == [NEW] and svc.store.count_pending_ops("a") == 2


def test_recording_a_role_keeps_what_was_saved_meanwhile(
    tmp_path: Path, client: type[Client]
) -> None:
    svc = _service(tmp_path)
    old = AccountService(svc.accounts.get("a"), svc.accounts, svc.store)
    svc.account.signature = "Regards"
    svc.accounts.save(svc.account)
    payload = {"ids": [], "sources": [], "dest": "Junk", "record_role": "spam"}
    svc.store.enqueue_op("a", "move", payload)
    assert actions.run_pending(old) == (1, 0)
    stored = svc.accounts.get("a")
    assert stored and (stored.signature, stored.roles["spam"]) == ("Regards", "Junk")


def test_stopping_ends_a_long_queue_between_two_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, client: type[Client]
) -> None:
    svc = _service(tmp_path)
    _queue_imports(svc, 5)
    assert actions.run_pending(svc, stop=lambda: len(client.done) >= 2) == (2, 0)
    assert svc.store.count_pending_ops("a", imports=True) == 3


def test_reading_the_imports_lane_uses_its_index(tmp_path: Path) -> None:
    store = _service(tmp_path).store
    plan = store.query(
        "EXPLAIN QUERY PLAN SELECT id FROM pending_ops WHERE account = ? AND id > ? "
        "AND (op = 'import') = 0 ORDER BY id LIMIT ?",
        ("a", 0, 1),
    )
    assert "pending_ops_lane" in plan[0]["detail"], plan[0]["detail"]


def test_a_database_from_before_imports_gets_the_new_column(tmp_path: Path) -> None:
    import sqlite3

    path = tmp_path / "old.db"
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE pending_ops (id INTEGER PRIMARY KEY AUTOINCREMENT, account TEXT NOT NULL,"
            " op TEXT NOT NULL, payload TEXT NOT NULL, created REAL NOT NULL,"
            " attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT)"
        )
        conn.execute(
            "INSERT INTO pending_ops (account, op, payload, created) VALUES ('a','x','{}',1)"
        )
    store = Store(path)
    assert [op["op"] for op in store.pending_ops("a", imports=False)] == ["x"]
    assert store.next_import("a", 0) is None
    Store(path)  # and once is enough
