"""mbsync with lists from here does what it does with the server's own.

After every sync, the messages here and on the server have to be the same, with
the same flags, whatever happened on either side: nothing lost, nothing back.
"""

from __future__ import annotations

import imaplib
import logging
import random
import re
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from metomail import lists, mbsync
from metomail.imap import ImapError
from metomail.progress import Progress
from tests.conftest import sync
from tests.integration import seed
from tests.integration.conftest import HOST, PASSWORD, PORT, imap

pytestmark = pytest.mark.integration

FOLDERS = ["INBOX", "Archive", "Cloud Providers"]
LETTERS = {"\\Seen": "S", "\\Flagged": "F", "\\Answered": "R"}

# Message-ID: the flags of each copy
Box = dict[str, list[str]]


@pytest.fixture(autouse=True)
def every_folder(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """As if every list took long."""
    monkeypatch.setattr(lists, "SLOW", 0.0)
    caplog.set_level(logging.DEBUG, logger="metomail.sync")


def _id(mail: bytes) -> str:
    return re.search(rb"(?im)^Message-ID: *<(.*)>\r?$", mail)[1].decode()  # type: ignore[index]


class Both:
    """The server's side and ours, of one account."""

    def __init__(self, client: TestClient, account: dict, log: pytest.LogCaptureFixture):
        self.client, self.aid, self.user, self.log = client, account["id"], account["email"], log
        self.mail_dir: Path = client.app.state.ctx.accounts.mail_dir(self.aid)  # type: ignore[attr-defined]
        self.conn = imap(self.user)

    def uids(self, folder: str) -> list[str]:
        assert self.conn.select(f'"{folder}"')[0] == "OK"
        return self.conn.uid("SEARCH", "ALL")[1][0].decode().split()

    def there(self, folder: str) -> Box:
        out: Box = {}
        if self.uids(folder):
            asked = "(FLAGS BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])"
            for part in self.conn.uid("FETCH", "1:*", asked)[1]:
                if isinstance(part, tuple):
                    flags = re.search(rb"FLAGS \(([^)]*)\)", part[0])[1].decode()  # type: ignore[index]
                    letters = "".join(sorted(v for k, v in LETTERS.items() if k in flags))
                    out.setdefault(_id(part[1]), []).append(letters)
        return {k: sorted(v) for k, v in out.items()}

    def here(self, folder: str) -> Box:
        out: Box = {}
        for path in [
            *(self.mail_dir / folder).glob("cur/*"),
            *(self.mail_dir / folder).glob("new/*"),
        ]:
            letters = "".join(sorted(c for c in path.name.partition(":2,")[2] if c in "SFR"))
            out.setdefault(_id(path.read_bytes()), []).append(letters)
        return {k: sorted(v) for k, v in out.items()}

    def files(self, folder: str) -> list[Path]:
        return sorted((self.mail_dir / folder).glob("cur/*"))

    def sync(self) -> dict:
        self.log.clear()
        return sync(self.client, self.aid)

    def known(self, folder: str) -> int | None:
        """For how many messages the last sync's relay answered, if it did."""
        found = [
            re.search(rf": {re.escape(folder)}: answered for (\d+) messages", r.getMessage())
            for r in self.log.records
        ]
        numbers = [int(m[1]) for m in found if m]
        return numbers[-1] if numbers else None

    def kept(self, folder: str) -> dict[int, str]:
        account = self.client.app.state.ctx.engine.get(self.aid).svc.account  # type: ignore[attr-defined]
        directory = self.mail_dir.parents[1] / "accounts" / self.aid / "lists"
        book = lists.Book(directory, mbsync.server_id(account), folder).load()
        assert book.known, folder
        return book.known.flags

    def said(self, folder: str) -> dict[int, str]:
        assert self.conn.select(f'"{folder}"')[0] == "OK"
        lines = self.conn.uid("FETCH", "1:*", "(UID FLAGS)")[1]
        return dict(row for line in lines if isinstance(line, bytes) and (row := lists.parse(line)))

    def same(self) -> None:
        for folder in FOLDERS:
            assert self.here(folder) == self.there(folder), folder


@pytest.fixture
def both(app_client: TestClient, account: dict, caplog: pytest.LogCaptureFixture) -> Both:
    out = Both(app_client, account, caplog)
    assert out.sync()["state"] == "idle"  # the server's whole lists, written down
    out.same()
    return out


def test_the_list_comes_from_here_from_the_second_sync_on(both: Both) -> None:
    assert both.known("Archive") is None
    assert both.sync()["error"] == ""
    assert both.known("Archive") == 5
    both.same()


@pytest.mark.parametrize("dice", range(3))
def test_whatever_happens_on_both_sides(both: Both, dice: int) -> None:
    roll = random.Random(dice)  # noqa: S311
    number = 1000
    for _ in range(6):
        for folder in FOLDERS:
            there = both.uids(folder)
            for uid in roll.sample(there, min(len(there), roll.randint(0, 3))):
                flag, how = roll.choice(list(LETTERS)), roll.choice(["+FLAGS", "-FLAGS"])
                both.conn.uid("STORE", uid, how, f"({flag})")
            for uid in roll.sample(there, min(len(there), roll.choice([0, 0, 1, 2]))):
                if roll.random() < 0.5:
                    both.conn.uid("COPY", uid, f'"{roll.choice(FOLDERS)}"')
                both.conn.uid("STORE", uid, "+FLAGS", "(\\Deleted)")
            both.conn.expunge()
            for _ in range(roll.choice([0, 0, 1, 3])):
                number += 1
                flags = f"({roll.choice(list(LETTERS))})" if roll.random() < 0.5 else None
                both.conn.append(
                    f'"{folder}"',
                    flags,
                    None,
                    seed.message(number, folder, both.user),  # type: ignore[arg-type]
                )
            for path in both.files(folder)[:: roll.randint(2, 5)]:
                name, _, letters = path.name.partition(":2,")
                letters = "".join(sorted(set(letters) ^ {roll.choice("SFR")}))
                path.rename(path.with_name(f"{name}:2,{letters}"))
        status = both.sync()
        assert (status["state"], status["error"]) == ("idle", "")
        assert all(both.known(folder) is not None for folder in FOLDERS)
        for folder in FOLDERS:  # with what mbsync has just changed there
            assert both.kept(folder) == both.said(folder)
        # What changed on both sides at once settles with the next one.
        status = both.sync()
        assert (status["state"], status["error"]) == ("idle", "")
        both.same()


def _worker(both: Both):
    return both.client.app.state.ctx.engine.get(both.aid)  # type: ignore[attr-defined]


def _before_mbsync(monkeypatch: pytest.MonkeyPatch, mailbox: str, happens) -> None:
    """What happens between the worker's question and mbsync's, once."""
    right = lists.prepare

    def prepare(conn, book: lists.Book) -> str:
        why = right(conn, book)
        if book.mailbox == mailbox:
            monkeypatch.setattr(lists, "prepare", right)
            happens(book)
        return why

    monkeypatch.setattr(lists, "prepare", prepare)


def test_a_list_that_lacks_messages_or_has_too_many_is_put_right(
    both: Both, monkeypatch: pytest.MonkeyPatch
) -> None:
    def spoil(book: lists.Book) -> None:
        assert book.known
        del book.known.flags[min(book.known.flags)]
        book.known.flags[999] = "\\Seen"
        book.save()

    before = both.here("Archive")
    _before_mbsync(monkeypatch, "Archive", spoil)
    status = both.sync()
    assert (status["state"], status["error"]) == ("idle", "")
    assert both.known("Archive") == 5
    assert both.here("Archive") == before
    both.same()


def test_what_changes_on_the_server_meanwhile_is_not_lost(
    both: Both, monkeypatch: pytest.MonkeyPatch
) -> None:
    def meanwhile(book: lists.Book) -> None:
        first, second, third, *_ = both.uids("Archive")
        both.conn.uid("STORE", first, "+FLAGS", "(\\Deleted)")
        both.conn.expunge()
        both.conn.uid("STORE", second, "+FLAGS", "(\\Flagged)")
        both.conn.uid("COPY", third, "INBOX")
        for n in (3000, 3001):
            both.conn.append("Archive", "(\\Seen)", None, seed.message(n, "Archive", both.user))  # type: ignore[arg-type]

    _before_mbsync(monkeypatch, "Archive", meanwhile)
    assert both.sync()["error"] == ""
    assert both.known("Archive") == 6
    assert both.here("Archive").keys() == both.there("Archive").keys()
    assert both.sync()["error"] == ""
    both.same()


def test_a_deletion_undone_meanwhile_is_undone_here_too(
    both: Both, monkeypatch: pytest.MonkeyPatch
) -> None:
    """mbsync removes the local copy of a message flagged \\Deleted, and never
    fetches it again: it must not hear of a flag that is no longer there."""
    first = both.uids("Archive")[0]
    both.conn.uid("STORE", first, "+FLAGS", "(\\Deleted)")

    def undo(book: lists.Book) -> None:
        assert book.known
        assert "\\Deleted" in book.known.flags[int(first)]
        both.uids("Archive")
        both.conn.uid("STORE", first, "-FLAGS", "(\\Deleted)")

    before = both.here("Archive")
    _before_mbsync(monkeypatch, "Archive", undo)
    assert both.sync()["error"] == ""
    assert both.known("Archive") == 5
    assert both.here("Archive") == before
    assert both.sync()["error"] == ""
    both.same()


def test_a_new_message_is_not_taken_for_one_that_went(
    both: Both, monkeypatch: pytest.MonkeyPatch
) -> None:
    """isync 1.5 finds a message that goes by its place in the list. One wrong
    place, and it took a new message for that one, which then never came."""

    def meanwhile(book: lists.Book) -> None:
        both.conn.uid("STORE", both.uids("Archive")[1], "+FLAGS", "(\\Deleted)")
        both.conn.expunge()

    for n in range(3100, 3103):
        both.conn.append("Archive", None, None, seed.message(n, "Archive", both.user))  # type: ignore[arg-type]
    _before_mbsync(monkeypatch, "Archive", meanwhile)
    _relay_with(
        both,
        monkeypatch,
        _MEANWHILE.format(
            host=HOST,
            port=int(PORT or 143),
            user=both.user,
            password=PASSWORD,
            does='c.uid("STORE", uids[-1], "+FLAGS", "(\\\\Deleted)"); c.expunge()',
        ),
    )
    both.sync()
    monkeypatch.undo()
    monkeypatch.setattr(lists, "SLOW", 0.0)
    for _ in range(2):
        assert both.sync()["error"] == ""
        both.same()


def test_when_the_tunnel_times_out_the_same_sync_goes_on_without_it(
    both: Both, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = mbsync.run

    def time_out(config, group, on_event, *args, **kwargs) -> int:
        if "Tunnel" not in config.read_text():
            return run(config, group, on_event, *args, **kwargs)
        on_event(mbsync.parse_line("metomail relay: started"))
        on_event(mbsync.parse_line("Socket error on tunnel 'PYTHONPATH=': timeout."))
        return 1

    monkeypatch.setattr(mbsync, "run", time_out)
    both.conn.append("Archive", None, None, seed.message(3200, "Archive", both.user))  # type: ignore[arg-type]
    status = both.sync()
    assert (status["state"], status["error"]) == ("idle", "")
    both.same()


_MEANWHILE = """
import imaplib, sys
from metomail import relay
question = relay.Relay._question
def asked(self, line, tag, upto):
    mine = question(self, line, tag, upto)
    if self._mailbox == "Archive":
        c = imaplib.IMAP4({host!r}, {port}); c.login({user!r}, {password!r}); c.select("Archive")
        uids = c.uid("SEARCH", "ALL")[1][0].split()
        {does}
    return mine
relay.Relay._question = asked
sys.exit(relay.main(sys.argv[1:]))
"""


@pytest.mark.parametrize(
    "does",
    [
        'c.uid("STORE", uids[1], "+FLAGS", "(\\\\Deleted)"); c.expunge()',
        'c.uid("STORE", uids[1], "+FLAGS", "(\\\\Flagged)")',
        'c.append("Archive", None, None, b"Message-ID: <late@x>\\r\\n\\r\\nx\\r\\n")',
    ],
)
def test_what_changes_while_mbsync_asks_is_not_lost(
    both: Both, monkeypatch: pytest.MonkeyPatch, does: str
) -> None:
    _relay_with(
        both,
        monkeypatch,
        _MEANWHILE.format(
            host=HOST, port=int(PORT or 143), user=both.user, password=PASSWORD, does=does
        ),
    )
    status = both.sync()
    assert (status["state"], status["error"]) == ("idle", "")
    monkeypatch.undo()
    monkeypatch.setattr(lists, "SLOW", 0.0)
    for _ in range(2):  # a list that was not whole is not kept, and made anew
        assert both.sync()["error"] == ""
        both.same()


def _relay_with(both: Both, monkeypatch: pytest.MonkeyPatch, script: str) -> None:
    """Have mbsync run a relay that is not quite itself."""
    command = mbsync.tunnel_cmd
    path = both.mail_dir.parent / "relay.py"
    path.write_text(script)
    monkeypatch.setattr(
        mbsync,
        "tunnel_cmd",
        lambda account, accounts, asked: command(account, accounts, asked).replace(
            "-m metomail.relay", str(path)
        ),
    )


def test_a_whole_list_that_was_not_expected_is_given_its_time(
    both: Both, monkeypatch: pytest.MonkeyPatch
) -> None:
    _relay_with(
        both,
        monkeypatch,
        "import sys; from metomail import relay; relay.MANY_NEW = -1\n"
        "sys.exit(relay.main(sys.argv[1:]))",
    )
    whole: list[str] = []
    monkeypatch.setattr(Progress, "whole", lambda self, folder: whole.append(folder))
    assert both.sync()["error"] == ""
    assert both.known("Archive") is None
    assert set(FOLDERS) <= set(whole)
    both.same()


def test_after_a_crash_of_mbsync_the_same_sync_goes_on_without_the_relay(
    both: Both, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As isync 1.5.1 does when a number it is told is of no message."""
    run = mbsync.run

    def crash(config, *args, **kwargs) -> int:
        code = run(config, *args, **kwargs)
        return -6 if "Tunnel" in config.read_text() else code

    monkeypatch.setattr(mbsync, "run", crash)
    status = both.sync()
    assert (status["state"], status["error"]) == ("idle", "")
    assert any("without the relay: mbsync exited with" in r.getMessage() for r in both.log.records)


def test_after_three_times_in_a_row_the_server_gives_its_lists(
    both: Both, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = _worker(both)
    monkeypatch.setattr(mbsync, "tunnel_cmd", lambda account, accounts, asked: "exit 3")
    for _ in range(worker.GAVE_UP):
        status = both.sync()
        assert (status["state"], status["error"]) == ("idle", "")
        assert any("without the relay" in r.getMessage() for r in both.log.records)
    both.sync()
    assert not any("without the relay" in r.getMessage() for r in both.log.records)
    assert set(FOLDERS) <= {name for _, name in worker._directly}
    both.same()


@pytest.mark.parametrize("after", [0, 30, 200, 700, 1500])
def test_a_connection_that_breaks_deletes_nothing(
    both: Both, monkeypatch: pytest.MonkeyPatch, after: int
) -> None:
    """Cut off after so many bytes for mbsync, be they the server's or ours."""
    with monkeypatch.context() as m:
        _relay_with(
            both,
            m,
            "import sys; from metomail import relay; old = relay.Relay.from_server; n = [0]\n"
            "def new(self, data):\n"
            "    old(self, data); n[0] += len(self.to_mbsync)\n"
            f"    if n[0] > {after}: raise ConnectionResetError\n"
            "relay.Relay.from_server = new; sys.exit(relay.main(sys.argv[1:]))",
        )
        before = {folder: both.here(folder) for folder in FOLDERS}
        status = both.sync()
        assert {folder: both.here(folder) for folder in FOLDERS} == before
        assert status["state"] == "error" or status["error"]
    both.conn.append("Archive", None, None, seed.message(2001, "Archive", both.user))  # type: ignore[arg-type]
    assert both.sync()["error"] == ""
    both.same()


def test_a_refused_password_is_tried_once(both: Both, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = both.client.app.state.ctx  # type: ignore[attr-defined]
    ctx.accounts.password_file(both.aid, "imap").write_text("wrong")
    monkeypatch.setattr(mbsync, "run", lambda *a, **k: pytest.fail("tried again"))
    status = both.sync()
    assert (status["state"], status["error_kind"]) == ("error", "auth")


def test_a_server_that_lets_no_more_connections_in_is_mbsyncs_to_report(
    both: Both, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(*args, **kwargs):
        raise ImapError("The server does not let us in right now", "limit")

    monkeypatch.setattr("metomail.sync.connect", full)
    status = both.sync()
    assert (status["state"], status["error"]) == ("idle", "")
    assert both.known("Archive") is None
    both.same()


def test_a_server_that_does_not_number_changes_is_asked_once_a_day(
    both: Both, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lists, "able", lambda conn: False)
    assert both.sync()["error"] == ""
    monkeypatch.setattr("metomail.sync.connect", lambda *a, **k: pytest.fail("asked again"))
    assert both.sync()["error"] == ""
    both.same()


@pytest.mark.parametrize("refusal", [lists.NotNow, lists.Unable])
def test_a_folder_that_was_not_asked_for_is_not_answered_from_the_last_time(
    both: Both, monkeypatch: pytest.MonkeyPatch, refusal: type[Exception]
) -> None:
    """The other folders still go through the relay, and so does this one."""
    assert both.sync()["error"] == ""
    right = lists.prepare
    refuses = [True]

    def prepare(conn, book: lists.Book) -> str:
        if book.mailbox == "Archive" and refuses:
            raise refusal("not now")
        return right(conn, book)

    monkeypatch.setattr(lists, "prepare", prepare)
    first, second, *_ = both.uids("Archive")
    both.conn.uid("STORE", first, "+FLAGS", "(\\Flagged)")
    assert both.sync()["error"] == ""
    assert (both.known("Archive"), both.known("INBOX")) == (None, len(both.uids("INBOX")))
    both.same()
    refuses.clear()
    both.uids("Archive")
    both.conn.uid("STORE", second, "+FLAGS", "(\\Flagged)")
    assert both.sync()["error"] == ""
    both.same()
    # A refusal may be for now; what it cannot do, it will not learn soon.
    assert (both.known("Archive") is not None) == (refusal is lists.NotNow)


def test_a_server_that_fails_at_the_question_is_not_asked_for_ever(
    both: Both, monkeypatch: pytest.MonkeyPatch
) -> None:
    def prepare(conn, book: lists.Book) -> str:
        asked.append(book.mailbox)
        raise TimeoutError("timed out")

    asked: list[str] = []
    monkeypatch.setattr(lists, "prepare", prepare)
    worker = _worker(both)
    for _ in range(worker.GAVE_UP + 2):
        assert both.sync()["error"] == ""
    assert len(asked) == worker.GAVE_UP
    both.same()


@pytest.mark.parametrize(("told", "quick"), [(3, False), (lists.FEW, True)])
def test_a_question_that_takes_longer_than_the_list_is_not_worth_it(
    both: Both, monkeypatch: pytest.MonkeyPatch, told: int, quick: bool
) -> None:
    """Unless much has changed: then the next answer is short again."""
    right, clock = lists.prepare, [0.0]

    def prepare(conn, book: lists.Book) -> str:
        why = right(conn, book)
        book.told = told
        clock[0] += 60
        return why

    monkeypatch.setattr(lists, "prepare", prepare)
    now = time.monotonic
    monkeypatch.setattr("metomail.sync.time.monotonic", lambda: now() + clock[0])
    assert both.sync()["error"] == ""
    assert both.known("Archive") == 5, "it was asked for, and is good"
    both.sync()
    assert (both.known("Archive") is not None) == quick
    both.same()


def test_the_worker_stops_while_it_waits_for_an_answer(
    both: Both, monkeypatch: pytest.MonkeyPatch
) -> None:
    waits = threading.Event()

    def prepare(conn, book: lists.Book) -> str:
        waits.set()
        assert conn.sock.recv(1) == b""
        raise imaplib.IMAP4.abort("the connection ended")

    monkeypatch.setattr(lists, "prepare", prepare)
    worker = _worker(both)
    running = threading.Thread(target=worker.sync)
    running.start()
    assert waits.wait(10)
    began = time.monotonic()
    worker.end()
    running.join(10)
    assert not running.is_alive()
    assert time.monotonic() - began < 3
    assert worker._asks is None
    assert not any("could not ask" in r.getMessage() for r in both.log.records)


def test_a_password_file_with_a_newline_at_its_end_is_good(both: Both) -> None:
    """mbsync drops it, and so the account worked before anyone else asked."""
    path = both.client.app.state.ctx.accounts.password_file(both.aid, "imap")  # type: ignore[attr-defined]
    path.write_text(path.read_text() + "\n")
    assert both.sync()["error"] == ""
    assert both.known("Archive") == 5
