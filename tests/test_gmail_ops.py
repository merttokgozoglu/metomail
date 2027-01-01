"""Gmail operations against a scripted stand-in for imaplib.

There is no Gmail in CI, so these pin down what metomail *sends*: the IMAP
commands, their arguments and how replies are read. They cannot prove how
Gmail reacts; see the UNVERIFIED notes in metomail/imap.py.
"""

from __future__ import annotations

import dataclasses
import hashlib
import imaplib
import json
import re
import time
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from metomail import gmail, imap, sync
from metomail.accounts import Account, Server
from metomail.notmuch import RENAMED, id_of_file, stored_id
from tests.fake_gmail import FakeGmail

# A state file that says so: no daily check is due.
CHECKED_NOW = json.dumps({"uidvalidity": 7, "all_checked": time.time()})


class FakeConn:
    def __init__(
        self,
        folders: dict[str, dict[str, list[bytes]]],
        caps=("IMAP4REV1", "X-GM-EXT-1", "CONDSTORE", "ENABLE"),
    ):
        self.folders = folders  # folder -> message-id -> [uid]
        self.untagged_responses: dict[str, list[bytes]] = {}
        self.capabilities = caps
        self.selected: str | None = None
        self.calls: list[tuple[Any, ...]] = []
        self.responses: dict[str, list[bytes]] = {}
        self.fetch_data: list[Any] = []
        self.inbox_uids: list[int] = []
        self.id_fetch: list[Any] = []
        self.inbox_search_typ = "OK"
        self.id_fetch_typ = "OK"
        self.label_fetch_typ = "OK"

    def select(self, mailbox: str, readonly: bool = False):
        name = mailbox.strip('"')
        self.calls.append(("SELECT", name))
        if name not in self.folders:
            return "NO", [b"no such folder"]
        self.selected = name
        return "OK", [str(len(self.folders[name])).encode()]

    def enable(self, cap: str):
        self.calls.append(("ENABLE", cap))
        return "OK", []

    def response(self, name: str):
        return name, self.responses.get(name, [None])

    def uid(self, command: str, *args: str):
        if args[0] == gmail.NOBODY:
            return "OK", [None]
        self.calls.append((command, *args))
        if command == "SEARCH" and "X-GM-LABELS" in args:
            low, high = (int(x) for x in args[1].split(":"))
            found = [u for u in self.inbox_uids if low <= u <= high]
            return self.inbox_search_typ, [b" ".join(str(u).encode() for u in found)]
        if command == "SEARCH":
            mid = args[1].split("rfc822msgid:")[1].rstrip('"')
            uids = self.folders.get(self.selected or "", {}).get(mid, [])
            return "OK", [b" ".join(uids)]
        if command == "FETCH":
            if args[1].startswith("(UID) "):
                return "OK", [item[0] + b")" for item in self.fetch_data if len(item) > 1]
            if "X-GM-LABELS" not in args[1]:
                return self.id_fetch_typ, self.id_fetch
            return self.label_fetch_typ, self.fetch_data
        return "OK", [b""]

    def list(self, ref='""', pattern="*"):
        return "OK", [b'(\\HasNoChildren) "/" "x"']

    def create(self, name):
        self.calls.append(("CREATE", name))
        return "OK", []

    def subscribe(self, name):
        return "OK", []

    def logout(self):
        self.calls.append(("LOGOUT",))


ALL = "[Gmail]/All Mail"
ACCOUNT = Account(
    id="g",
    email="me@gmail.com",
    provider="gmail",
    topology="allmail",
    imap=Server("imap.gmail.com", 993, "ssl", "me@gmail.com"),
    roles={"inbox": "INBOX", "all": ALL, "trash": "[Gmail]/Trash", "spam": "[Gmail]/Spam"},
    gmail_labels=True,
)


@pytest.fixture
def conn(monkeypatch: pytest.MonkeyPatch) -> FakeConn:
    fake = FakeConn({ALL: {"a@x": [b"10"]}, "[Gmail]/Trash": {"t@x": [b"3"]}, "INBOX": {}})
    monkeypatch.setattr(imap, "connect", lambda server, password: fake)
    monkeypatch.setattr(gmail, "connect", lambda server, password: fake)
    return fake


def test_trash_copies_out_of_all_mail(conn: FakeConn) -> None:
    client = imap.WriteClient(ACCOUNT.imap, "pw", ALL)
    assert client.move([ALL, "[Gmail]/Trash"], "a@x", "[Gmail]/Trash") == imap.Outcome.DONE
    assert ("COPY", "10", '"[Gmail]/Trash"') in conn.calls


def test_restore_moves_out_of_trash(conn: FakeConn) -> None:
    # Restoring must MOVE out of Trash: a COPY would leave it there to be purged.
    conn.capabilities = (*conn.capabilities, "MOVE")
    client = imap.WriteClient(ACCOUNT.imap, "pw", ALL)
    assert client.move([ALL, "[Gmail]/Trash"], "t@x", "INBOX") == imap.Outcome.DONE
    assert ("MOVE", "3", '"INBOX"') in conn.calls
    assert not [c for c in conn.calls if c[0] == "COPY"]


def test_missing_message_is_reported_not_guessed(conn: FakeConn) -> None:
    client = imap.WriteClient(ACCOUNT.imap, "pw", ALL)
    assert client.move([ALL], "nope@x", "[Gmail]/Trash") == imap.Outcome.ABSENT
    assert not [c for c in conn.calls if c[0] in ("COPY", "MOVE")]


def test_label_changes_are_mutf7_encoded(conn: FakeConn) -> None:
    client = imap.WriteClient(ACCOUNT.imap, "pw", ALL)
    assert client.gmail_labels("a@x", ["Görev"], ["Old one"]) == imap.Outcome.DONE
    assert ("STORE", "10", "+X-GM-LABELS", '("G&APY-rev")') in conn.calls
    assert ("STORE", "10", "-X-GM-LABELS", '("Old one")') in conn.calls


def test_archive_removes_the_inbox_label(conn: FakeConn) -> None:
    client = imap.WriteClient(ACCOUNT.imap, "pw", ALL)
    assert client.gmail_labels("a@x", [], ["\\Inbox"]) == imap.Outcome.DONE
    assert ("STORE", "10", "-X-GM-LABELS", "(\\Inbox)") in conn.calls


def test_duplicate_message_ids_are_not_moved(conn: FakeConn) -> None:
    conn.folders[ALL]["dup@x"] = [b"10", b"11"]
    client = imap.WriteClient(ACCOUNT.imap, "pw", ALL)
    assert client.move([ALL], "dup@x", "[Gmail]/Trash") == imap.Outcome.AMBIGUOUS
    assert not [c for c in conn.calls if c[0] in ("COPY", "MOVE")]


class FakeNM:
    def __init__(
        self,
        mail_dir: Path,
        local: set[str],
        inbox: set[str] = frozenset(),
        mirrored: set[str] = frozenset(),
        renamed: list[Path] = (),  # type: ignore[assignment]
    ):
        self.mail_dir = mail_dir
        self.local = set(local)
        self.inbox = set(inbox)
        self.mirrored = set(mirrored)  # files in the local INBOX folder
        self.renamed = [str(p) for p in renamed]  # files under an id of notmuch's own
        self.batches: list = []

    def tag_batch(self, ops):
        self.batches.append(ops)

    def search_files(self, query):
        assert query == "mid:/^notmuch-sha1-/"
        return self.renamed

    def search_messages(self, query, offset, limit, include_excluded=True):
        if query == "*":
            return sorted(self.local)
        if query == "tag:inbox":
            return sorted(self.inbox)
        if query == 'folder:"INBOX"':
            return sorted(self.mirrored)
        return [m for m in self.local if f'"{m}"' in query]


def _pulled(tmp_path: Path, uid: int) -> None:
    box = tmp_path / "[Gmail]" / "All Mail"
    box.mkdir(parents=True, exist_ok=True)
    (box / ".mbsyncstate").write_text(f"FarUidValidity 7\nMaxPulledUid {uid}\n")


def _labels(uid: int, mid: str, labels: str) -> list:
    head = f"{uid} (UID {uid} X-GM-LABELS ({labels}) BODY[HEADER.FIELDS (MESSAGE-ID)] {{20}}"
    return [(head.encode(), f"Message-ID: <{mid}>\r\n\r\n".encode()), b")"]


def _ops(nm: FakeNM) -> dict[str, tuple[list[str], list[str]]]:
    return {q: (a, r) for batch in nm.batches for a, r, q in batch}


def test_first_run_applies_labels_and_the_inbox_label(conn: FakeConn, tmp_path: Path) -> None:
    _pulled(tmp_path, 2)
    conn.responses = {"UIDVALIDITY": [b"7"], "UIDNEXT": [b"3"], "HIGHESTMODSEQ": [b"100"]}
    conn.fetch_data = _labels(1, "m1@x", '"\\\\Inbox" Work') + _labels(2, "m2@x", "Travel")
    nm = FakeNM(tmp_path, {"m1@x", "m2@x"})
    gmail.LabelSync(ACCOUNT, nm, "pw").run()  # type: ignore[arg-type]
    ops = _ops(nm)
    assert ops['id:"m1@x"'][0] == ["Work", "inbox"]
    assert "inbox" in ops['id:"m2@x"'][1] and ops['id:"m2@x"'][0] == ["Travel"]
    assert ("ENABLE", "CONDSTORE") in conn.calls


def test_scan_is_bounded_by_what_mbsync_downloaded(conn: FakeConn, tmp_path: Path) -> None:
    _pulled(tmp_path, 2)
    conn.responses = {"UIDVALIDITY": [b"7"], "UIDNEXT": [b"1000"], "HIGHESTMODSEQ": [b"5"]}
    gmail.LabelSync(ACCOUNT, FakeNM(tmp_path, set()), "pw").run()  # type: ignore[arg-type]
    fetched = [c[1] for c in conn.calls if c[0] == "FETCH" and "X-GM-LABELS" in c[2]]
    assert fetched == ["1:2"]


def test_label_changes_on_old_messages_use_condstore(conn: FakeConn, tmp_path: Path) -> None:
    _pulled(tmp_path, 2)
    (tmp_path / gmail.STATE_FILE).write_text(
        json.dumps(json.loads(CHECKED_NOW) | {"last_uid": 2, "modseq": 100, "labels": ["Work"]})
    )
    conn.responses = {"UIDVALIDITY": [b"7"], "UIDNEXT": [b"3"], "HIGHESTMODSEQ": [b"120"]}
    conn.fetch_data = _labels(1, "m1@x", "Personal")
    nm = FakeNM(tmp_path, {"m1@x"})
    gmail.LabelSync(ACCOUNT, nm, "pw").run()  # type: ignore[arg-type]
    fetches = [c for c in conn.calls if c[0] == "FETCH"]
    assert fetches == [
        ("FETCH", "1:2", "(UID) (CHANGEDSINCE 100)"),
        ("FETCH", "1", "(UID X-GM-LABELS BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])"),
    ]
    add, remove = _ops(nm)['id:"m1@x"']
    assert add == ["Personal"] and "Work" in remove and "inbox" in remove


def test_messages_not_downloaded_are_asked_for_again(conn: FakeConn, tmp_path: Path) -> None:
    _pulled(tmp_path, 3)
    conn.responses = {"UIDVALIDITY": [b"7"], "UIDNEXT": [b"4"], "HIGHESTMODSEQ": [b"5"]}
    conn.fetch_data = (
        _labels(1, "m1@x", "Work")
        + _labels(2, "m2@x", "Travel")
        + [
            (b"3 (UID 3 BODY[HEADER.FIELDS (MESSAGE-ID)] {20}", b"Message-ID: <m3@x>\r\n\r\n"),
            b")",
        ]
    )
    nm = FakeNM(tmp_path, {"m1@x"})
    gmail.LabelSync(ACCOUNT, nm, "pw").run()  # type: ignore[arg-type]
    state = json.loads((tmp_path / gmail.STATE_FILE).read_text())
    assert state["last_uid"] == 3 and state["held"] == {"2": 1}
    assert set(_ops(nm)) == {'id:"m1@x"'}  # m3's unreadable reply changed nothing


def test_daily_inbox_check_repairs_drift_and_caches_ids(conn: FakeConn, tmp_path: Path) -> None:
    _pulled(tmp_path, 3)
    conn.responses = {"UIDVALIDITY": [b"7"], "UIDNEXT": [b"4"], "HIGHESTMODSEQ": [b"5"]}
    (tmp_path / gmail.STATE_FILE).write_text('{"uidvalidity": 7, "last_uid": 3, "modseq": 5}')
    conn.inbox_uids = [1, 2]
    conn.id_fetch = [
        (b"1 (UID 1 BODY[HEADER.FIELDS (MESSAGE-ID)] {20}", b"Message-ID: <m1@x>\r\n\r\n"),
        b")",
        (b"2 (UID 2 BODY[HEADER.FIELDS (MESSAGE-ID)] {20}", b"Message-ID: <m2@x>\r\n\r\n"),
        b")",
    ]
    nm = FakeNM(tmp_path, {"m1@x", "m2@x", "m3@x"}, inbox={"m2@x", "m3@x"})
    gmail.LabelSync(ACCOUNT, nm, "pw").run()  # type: ignore[arg-type]
    ops = _ops(nm)
    assert ops['id:"m1@x"'] == (["inbox"], [])  # in Gmail's Inbox, missing locally
    assert ops['id:"m3@x"'] == ([], ["inbox"])  # archived in Gmail, stale locally
    assert 'id:"m2@x"' not in ops
    # Within a day there is no second check; after it, cached ids are not refetched.
    conn.calls.clear()
    gmail.LabelSync(ACCOUNT, nm, "pw").run()  # type: ignore[arg-type]
    assert not [c for c in conn.calls if c[0] == "SEARCH"]
    state = json.loads((tmp_path / gmail.STATE_FILE).read_text())
    state["all_checked"] = 0
    (tmp_path / gmail.STATE_FILE).write_text(json.dumps(state))
    conn.calls.clear()
    gmail.LabelSync(ACCOUNT, nm, "pw").run()  # type: ignore[arg-type]
    assert not [c for c in conn.calls if c[0] == "FETCH" and "X-GM-LABELS" not in c[2]]


@pytest.mark.parametrize("failing", ["inbox_search_typ", "id_fetch_typ"])
def test_failed_inbox_check_removes_nothing(conn: FakeConn, tmp_path: Path, failing: str) -> None:
    # A partial list of Inbox messages must not read as "everything else was
    # archived": the check is skipped and tried again on the next sync.
    _pulled(tmp_path, 3)
    conn.responses = {"UIDVALIDITY": [b"7"], "UIDNEXT": [b"4"], "HIGHESTMODSEQ": [b"5"]}
    (tmp_path / gmail.STATE_FILE).write_text('{"uidvalidity": 7, "last_uid": 3, "modseq": 5}')
    conn.inbox_uids = [1]
    conn.id_fetch = [
        (b"1 (UID 1 BODY[HEADER.FIELDS (MESSAGE-ID)] {20}", b"Message-ID: <m1@x>\r\n\r\n"),
        b")",
    ]
    setattr(conn, failing, "NO")
    nm = FakeNM(tmp_path, {"m1@x", "m2@x"}, inbox={"m1@x", "m2@x"})
    gmail.LabelSync(ACCOUNT, nm, "pw").run()  # type: ignore[arg-type]
    assert _ops(nm) == {}
    assert "all_checked" not in json.loads((tmp_path / gmail.STATE_FILE).read_text())


def test_inbox_zero_is_a_valid_answer(conn: FakeConn, tmp_path: Path) -> None:
    _pulled(tmp_path, 3)
    conn.responses = {"UIDVALIDITY": [b"7"], "UIDNEXT": [b"4"], "HIGHESTMODSEQ": [b"5"]}
    (tmp_path / gmail.STATE_FILE).write_text('{"uidvalidity": 7, "last_uid": 3, "modseq": 5}')
    synthetic = "notmuch-sha1-2fc2f717297369efd7f05398e6c39b8f4a5f17c7"
    nm = FakeNM(tmp_path, {"m1@x", synthetic}, inbox={"m1@x", synthetic})
    gmail.LabelSync(ACCOUNT, nm, "pw").run()  # type: ignore[arg-type]
    # An id of notmuch's own cannot be in Gmail's answer: its labels decide.
    assert _ops(nm) == {'id:"m1@x"': ([], ["inbox"])}


def test_inbox_search_is_quoted_and_split_into_uid_spans(
    conn: FakeConn, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Gmail answers BAD to a bare \\Inbox, and one answer for a 180k-message
    # Inbox outgrows imaplib's 1 MB line limit (both measured 2026-12-07).
    monkeypatch.setattr(gmail, "INBOX_SEARCH_SPAN", 2)
    _pulled(tmp_path, 5)
    conn.responses = {"UIDVALIDITY": [b"7"], "UIDNEXT": [b"9"], "HIGHESTMODSEQ": [b"5"]}
    (tmp_path / gmail.STATE_FILE).write_text('{"uidvalidity": 7, "last_uid": 5, "modseq": 5}')
    conn.inbox_uids = [4, 7]
    conn.id_fetch = [
        (b"4 (UID 4 BODY[HEADER.FIELDS (MESSAGE-ID)] {20}", b"Message-ID: <m4@x>\r\n\r\n"),
        b")",
    ]
    nm = FakeNM(tmp_path, {"m4@x"})
    gmail.LabelSync(ACCOUNT, nm, "pw").run()  # type: ignore[arg-type]
    searches = [c[1:] for c in conn.calls if c[0] == "SEARCH"]
    assert searches == [
        ("UID", span, "X-GM-LABELS", '"\\\\Inbox"') for span in ("1:2", "3:4", "5:5")
    ]
    assert _ops(nm) == {'id:"m4@x"': (["inbox"], [])}


def test_no_inbox_check_without_mbsync_state(conn: FakeConn, tmp_path: Path) -> None:
    # Without the downloaded-UID bound every local message would look unlisted.
    conn.responses = {"UIDVALIDITY": [b"7"], "UIDNEXT": [b"9"], "HIGHESTMODSEQ": [b"5"]}
    nm = FakeNM(tmp_path, {"m1@x"}, inbox={"m1@x"})
    gmail.LabelSync(ACCOUNT, nm, "pw").run()  # type: ignore[arg-type]
    assert _ops(nm) == {}
    assert not [c for c in conn.calls if c[0] == "SEARCH"]


MANGLED = "x@Or\ufffdun-PC"  # how Gmail returns the id of a raw 0xFD byte
STORED = "x@Or\u00fdun-PC"  # how notmuch stores the same id (measured)


def test_ids_gmail_mangled_match_what_notmuch_stored(conn: FakeConn, tmp_path: Path) -> None:
    _pulled(tmp_path, 1)
    conn.responses = {"UIDVALIDITY": [b"7"], "UIDNEXT": [b"2"], "HIGHESTMODSEQ": [b"5"]}
    conn.fetch_data = _labels(1, MANGLED, "Work")
    (tmp_path / gmail.STATE_FILE).write_text(CHECKED_NOW)
    nm = FakeNM(tmp_path, {STORED, "plain@x"}, inbox={STORED})
    gmail.LabelSync(ACCOUNT, nm, "pw").run()  # type: ignore[arg-type]
    assert _ops(nm) == {f'id:"{STORED}"': (["Work"], ["inbox"])}
    assert json.loads((tmp_path / gmail.STATE_FILE).read_text())["last_uid"] == 1


def test_inbox_check_matches_mangled_ids(conn: FakeConn, tmp_path: Path) -> None:
    _pulled(tmp_path, 3)
    conn.responses = {"UIDVALIDITY": [b"7"], "UIDNEXT": [b"4"], "HIGHESTMODSEQ": [b"5"]}
    (tmp_path / gmail.STATE_FILE).write_text('{"uidvalidity": 7, "last_uid": 3, "modseq": 5}')
    conn.inbox_uids = [1, 2]
    conn.id_fetch = [
        (b"1 (UID 1 BODY[HEADER.FIELDS (MESSAGE-ID)] {20}", f"Message-ID: <{MANGLED}>".encode()),
        b")",
        (b"2 (UID 2 BODY[HEADER.FIELDS (MESSAGE-ID)] {20}", b"Message-ID: <kept@x>\r\n\r\n"),
        b")",
    ]
    other = "y@K\u00f6k-PC"  # stored like STORED, but Gmail did not list it
    nm = FakeNM(tmp_path, {STORED, "kept@x", other}, inbox={"kept@x", other})
    gmail.LabelSync(ACCOUNT, nm, "pw").run()  # type: ignore[arg-type]
    assert _ops(nm) == {f'id:"{STORED}"': (["inbox"], []), f'id:"{other}"': ([], ["inbox"])}


# --- messages their Message-ID does not lead to (1.7.0 left them out of the inbox) ---


def _renamed(data: bytes) -> str:
    return RENAMED + hashlib.sha1(data, usedforsecurity=False).hexdigest()


LONG = "a1B/" * 50 + "@mail.test"  # notmuch stores a hash of an id this long
HASHED = _renamed(LONG.encode() + b"\0")


def _stored(tmp_path: Path, uid: int, header: bytes) -> Path:
    """A message in All Mail, as mbsync stores it: its number here is not Gmail's."""
    box = tmp_path / "[Gmail]" / "All Mail"
    (box / "cur").mkdir(parents=True, exist_ok=True)
    path = box / "cur" / f"1798800000.1_{uid}.host,U={uid + 1000}:2,S"
    path.write_bytes(header + b"Subject: s\r\n\r\nMessage-ID: <in-the-body@x>\r\n")
    with open(box / ".mbsyncstate", "a") as f:
        f.write("" if "\n\n" in (box / ".mbsyncstate").read_text() else "\n")
        f.write(f"{uid} {uid + 1000} S\n")
    return path


def _nameless(uid: int, labels: str) -> list:
    """Gmail's answer for a message whose header it reads only in part."""
    head = f"{uid} (UID {uid} X-GM-LABELS ({labels}) BODY[HEADER.FIELDS (MESSAGE-ID)] {{2}}"
    return [(head.encode(), b"\r\n"), b")"]


def test_new_mail_with_a_long_message_id_reaches_the_inbox(conn: FakeConn, tmp_path: Path) -> None:
    _pulled(tmp_path, 1)
    conn.responses = {"UIDVALIDITY": [b"7"], "UIDNEXT": [b"2"], "HIGHESTMODSEQ": [b"5"]}
    conn.fetch_data = _labels(1, LONG, '"\\\\Inbox" Work')
    (tmp_path / gmail.STATE_FILE).write_text(CHECKED_NOW)
    nm = FakeNM(tmp_path, {HASHED})
    gmail.LabelSync(ACCOUNT, nm, "pw").run()  # type: ignore[arg-type]
    assert _ops(nm) == {f'id:"{HASHED}"': (["Work", "inbox"], [])}
    state = json.loads((tmp_path / gmail.STATE_FILE).read_text())
    assert state["last_uid"] == 1 and "held" not in state


def test_new_mail_without_an_id_from_gmail_is_found_by_its_number(
    conn: FakeConn, tmp_path: Path
) -> None:
    # Gmail ends a header at a line that is none ("References: <a@b" broken in
    # two), and says nothing of the Message-ID after it. notmuch reads on.
    _pulled(tmp_path, 4)
    unread = _stored(tmp_path, 1, b"References: <a@b\r\nc>\r\nMessage-ID: <after@x>\r\n")
    (unread.parent.parent / "new").mkdir()
    unread.rename(unread.parent.parent / "new" / unread.name.removesuffix(":2,S"))
    no_id = _stored(tmp_path, 2, b"From: x@y\r\n")
    mangled = "\u00fd" * 100 + "@x"  # 102 bytes as sent, 202 as notmuch counts them
    _stored(tmp_path, 3, b"Message-ID: <" + mangled.encode("latin-1") + b">\r\n")
    conn.responses = {"UIDVALIDITY": [b"7"], "UIDNEXT": [b"5"], "HIGHESTMODSEQ": [b"5"]}
    conn.fetch_data = (
        _nameless(1, '"\\\\Inbox"')
        + _nameless(2, "Work")
        + _labels(3, mangled.replace("\u00fd", "\ufffd"), "Travel")
        + _nameless(4, "Lost")  # mbsync could not fetch this one
    )
    (tmp_path / gmail.STATE_FILE).write_text(CHECKED_NOW)
    hashed = _renamed(no_id.read_bytes())
    nm = FakeNM(tmp_path, {"after@x", hashed, stored_id(mangled)})
    gmail.LabelSync(ACCOUNT, nm, "pw").run()  # type: ignore[arg-type]
    assert {q: add for q, (add, _) in _ops(nm).items()} == {
        'id:"after@x"': ["inbox"],
        f'id:"{hashed}"': ["Work"],
        f'id:"{stored_id(mangled)}"': ["Travel"],
    }
    state = json.loads((tmp_path / gmail.STATE_FILE).read_text())
    assert state["last_uid"] == 4 and list(state["held"]) == ["4"]


def test_the_first_check_after_an_update_brings_what_was_missed(
    conn: FakeConn, tmp_path: Path
) -> None:
    _pulled(tmp_path, 3)
    _stored(tmp_path, 2, b"References: <a@b\r\nc>\r\nMessage-ID: <after@x>\r\n")
    conn.responses = {"UIDVALIDITY": [b"7"], "UIDNEXT": [b"4"], "HIGHESTMODSEQ": [b"5"]}
    # As 1.7.0 left them: checked a moment ago, and the long id not found here.
    (tmp_path / gmail.STATE_FILE).write_text(
        '{"uidvalidity": 7, "last_uid": 3, "modseq": 5, "inbox_checked": 9e99}'
    )
    conn.inbox_uids = [1, 2]
    conn.id_fetch = [
        (b"1 (UID 1 BODY[HEADER.FIELDS (MESSAGE-ID)] {2}", f"Message-ID: <{LONG}>\r\n".encode()),
        b")",
        b"2 (FLAGS (\\Seen) UID 2)",  # read meanwhile, somewhere else
        (b"2 (UID 2 BODY[HEADER.FIELDS (MESSAGE-ID)] {2}", b"\r\n"),
        b")",
    ]
    nm = FakeNM(tmp_path, {HASHED, "after@x"})
    gmail.LabelSync(ACCOUNT, nm, "pw").run()  # type: ignore[arg-type]
    assert _ops(nm) == {f'id:"{HASHED}"': (["inbox"], []), 'id:"after@x"': (["inbox"], [])}
    assert json.loads((tmp_path / gmail.INBOX_CACHE).read_text()) == {"1": HASHED, "2": "after@x"}


def test_the_daily_check_reads_all_labels_of_messages_notmuch_renamed(
    conn: FakeConn, tmp_path: Path
) -> None:
    # Archived at Gmail while their labels could not be matched: neither the
    # Inbox check nor a later change would take them out of the inbox here.
    _pulled(tmp_path, 9)
    long_one = _stored(tmp_path, 4, b"Message-ID: <" + LONG.encode() + b">\r\n")
    no_id = _stored(tmp_path, 5, b"From: x@y\r\n")
    elsewhere = tmp_path / "[Gmail]" / "Spam" / "cur" / "1.host,U=1006:2,"
    elsewhere.parent.mkdir(parents=True)
    elsewhere.write_bytes(b"From: spam\r\n\r\n")
    _stored(tmp_path, 6, b"Message-ID: <plain@x>\r\n")  # the same number as the spam's
    only_here = _stored(tmp_path, 0, b"From: z@y\r\n")  # not on the server yet
    conn.responses = {"UIDVALIDITY": [b"7"], "UIDNEXT": [b"10"], "HIGHESTMODSEQ": [b"5"]}
    (tmp_path / gmail.STATE_FILE).write_text(
        '{"uidvalidity": 7, "last_uid": 9, "modseq": 5, "labels": ["Old"]}'
    )
    conn.fetch_data = _labels(4, LONG, "Work") + _nameless(5, '"\\\\Inbox"')
    hashed = _renamed(no_id.read_bytes())
    odd = [long_one, no_id, elsewhere, only_here]
    nm = FakeNM(tmp_path, {HASHED, hashed}, {HASHED}, renamed=odd)
    gmail.LabelSync(ACCOUNT, nm, "pw").run()  # type: ignore[arg-type]
    asked = [c[1] for c in conn.calls if c[0] == "FETCH" and "X-GM-LABELS" in c[2]]
    assert asked == ["4,5"]
    assert _ops(nm) == {
        f'id:"{HASHED}"': (["Work"], ["Old", "inbox"]),
        f'id:"{hashed}"': (["inbox"], ["Old", "Work"]),
    }


def test_numbers_from_before_all_mail_was_made_anew_name_no_message(
    conn: FakeConn, tmp_path: Path
) -> None:
    # mbsync refuses All Mail with another UIDVALIDITY and keeps the old numbers:
    # Gmail's new ones are other messages'.
    _pulled(tmp_path, 2)
    first = _stored(tmp_path, 1, b"From: x@y\r\n")
    second = _stored(tmp_path, 2, b"Message-ID: <" + LONG.encode() + b">\r\n")
    conn.responses = {"UIDVALIDITY": [b"8"], "UIDNEXT": [b"3"], "HIGHESTMODSEQ": [b"5"]}
    conn.fetch_data = _nameless(1, "Work") + _nameless(2, '"\\\\Inbox"')
    conn.inbox_uids = [2]
    conn.id_fetch = [(b"2 (UID 2 BODY[HEADER.FIELDS (MESSAGE-ID)] {2}", b"\r\n"), b")"]
    here = {_renamed(first.read_bytes()), HASHED}
    nm = FakeNM(tmp_path, here, {HASHED}, renamed=[first, second])
    gmail.LabelSync(ACCOUNT, nm, "pw").run()  # type: ignore[arg-type]
    assert _ops(nm) == {}


def test_a_message_notmuch_skipped_does_not_hold_the_cursor(conn: FakeConn, tmp_path: Path) -> None:
    _pulled(tmp_path, 2)
    _stored(tmp_path, 1, b"no header at all\r\nMessage-ID: <skipped@x>\r\n")
    conn.responses = {"UIDVALIDITY": [b"7"], "UIDNEXT": [b"3"], "HIGHESTMODSEQ": [b"5"]}
    conn.fetch_data = _nameless(1, "Work") + _labels(2, "m2@x", "Work")
    (tmp_path / gmail.STATE_FILE).write_text(CHECKED_NOW)
    nm = FakeNM(tmp_path, {"m2@x"})
    gmail.LabelSync(ACCOUNT, nm, "pw").run()  # type: ignore[arg-type]
    state = json.loads((tmp_path / gmail.STATE_FILE).read_text())
    assert state["last_uid"] == 2 and "held" not in state
    assert list(_ops(nm)) == ['id:"m2@x"']


def test_the_daily_check_leaves_messages_with_their_own_id_alone(
    conn: FakeConn, tmp_path: Path
) -> None:
    # Should a header be read as another message's id, that one keeps its labels.
    _pulled(tmp_path, 2)
    odd = _stored(tmp_path, 1, b"Message-ID: <victim@x>\r\n")
    odder = _stored(tmp_path, 2, b"Message-ID: <other@x>\r\n")
    conn.responses = {"UIDVALIDITY": [b"7"], "UIDNEXT": [b"3"], "HIGHESTMODSEQ": [b"5"]}
    (tmp_path / gmail.STATE_FILE).write_text(
        '{"uidvalidity": 7, "last_uid": 2, "modseq": 5, "labels": ["Work"]}'
    )
    conn.fetch_data = _labels(1, "victim@x", "Other") + _labels(2, "nobody@x", "Other")
    nm = FakeNM(tmp_path, {"victim@x"}, renamed=[odd, odder])
    gmail.LabelSync(ACCOUNT, nm, "pw").run()  # type: ignore[arg-type]
    assert [c[1] for c in conn.calls if c[0] == "FETCH"] == ["1,2"]
    assert _ops(nm) == {}
    assert "held" not in json.loads((tmp_path / gmail.STATE_FILE).read_text())


def test_news_of_a_flag_is_not_the_answer_for_an_id(conn: FakeConn, tmp_path: Path) -> None:
    _pulled(tmp_path, 2)
    conn.responses = {"UIDVALIDITY": [b"7"], "UIDNEXT": [b"3"], "HIGHESTMODSEQ": [b"5"]}
    (tmp_path / gmail.STATE_FILE).write_text('{"uidvalidity": 7, "last_uid": 2, "modseq": 5}')
    conn.inbox_uids = [2]
    conn.id_fetch = [b"2 (FLAGS (\\Seen) UID 2)"]  # read somewhere else just now
    nm = FakeNM(tmp_path, {"m2@x"}, inbox={"m2@x"})
    gmail.LabelSync(ACCOUNT, nm, "pw").run()  # type: ignore[arg-type]
    assert _ops(nm) == {}  # it is in Gmail's Inbox


def test_a_label_named_like_a_number_names_no_message(conn: FakeConn, tmp_path: Path) -> None:
    _pulled(tmp_path, 2)
    first, second = (_stored(tmp_path, n, f"From: {n}@y\r\n".encode()) for n in (1, 2))
    conn.responses = {"UIDVALIDITY": [b"7"], "UIDNEXT": [b"3"], "HIGHESTMODSEQ": [b"5"]}
    conn.fetch_data = [
        (b'2 (X-GM-LABELS ("UID 1" Work) UID 2 BODY[HEADER.FIELDS (MESSAGE-ID)] {2}', b"\r\n"),
        b")",
    ]
    (tmp_path / gmail.STATE_FILE).write_text(CHECKED_NOW)
    ids = [_renamed(p.read_bytes()) for p in (first, second)]
    nm = FakeNM(tmp_path, set(ids))
    gmail.LabelSync(ACCOUNT, nm, "pw").run()  # type: ignore[arg-type]
    assert {q: add for q, (add, _) in _ops(nm).items()} == {f'id:"{ids[1]}"': ["UID 1", "Work"]}


@pytest.mark.parametrize("downloading", [True, False])
def test_mail_without_an_id_is_in_the_inbox_once_during_the_first_download(
    conn: FakeConn, tmp_path: Path, downloading: bool
) -> None:
    # Its copy in the INBOX mirror has another hash (mbsync adds a line to each
    # file), and is in the inbox by its folder.
    _pulled(tmp_path, 2)
    first, second = (_stored(tmp_path, n, f"From: {n}@y\r\n".encode()) for n in (1, 2))
    conn.responses = {"UIDVALIDITY": [b"7"], "UIDNEXT": [b"3"], "HIGHESTMODSEQ": [b"5"]}
    conn.fetch_data = _nameless(1, '"\\\\Inbox" Work') + _nameless(2, "Work")
    conn.inbox_uids = [1]
    conn.id_fetch = [(b"1 (UID 1 BODY[HEADER.FIELDS (MESSAGE-ID)] {2}", b"\r\n"), b")"]
    if downloading:
        (tmp_path / gmail.FIRST_DOWNLOAD).touch()
    ids = [_renamed(p.read_bytes()) for p in (first, second)]
    nm = FakeNM(tmp_path, set(ids))
    gmail.LabelSync(ACCOUNT, nm, "pw").run()  # type: ignore[arg-type]
    added = [(q, add) for batch in nm.batches for add, _, q in batch if "inbox" in add]
    assert {q for q, _ in added} == (set() if downloading else {f'id:"{ids[0]}"'})
    assert (
        all("inbox" not in remove for batch in nm.batches for _, remove, _ in batch) is downloading
    )
    assert _ops(nm)[f'id:"{ids[1]}"'][0] == ["Work"]


def test_messages_that_never_come_are_not_asked_for_for_ever(
    conn: FakeConn, tmp_path: Path
) -> None:
    _pulled(tmp_path, 3)
    conn.responses = {"UIDVALIDITY": [b"7"], "UIDNEXT": [b"4"], "HIGHESTMODSEQ": [b"5"]}
    conn.fetch_data = _labels(1, "m1@x", "Work") + _labels(2, "gone@x", "Work")
    (tmp_path / gmail.STATE_FILE).write_text(CHECKED_NOW)
    nm = FakeNM(tmp_path, {"m1@x"})
    gmail.LabelSync(ACCOUNT, nm, "pw").run()  # type: ignore[arg-type]
    state = json.loads((tmp_path / gmail.STATE_FILE).read_text())
    assert state["last_uid"] == 3 and state["held"] == {"2": 1}
    state["held"]["2"] = gmail.MAX_TRIES
    (tmp_path / gmail.STATE_FILE).write_text(json.dumps(state))
    gmail.LabelSync(ACCOUNT, nm, "pw").run()  # type: ignore[arg-type]
    state = json.loads((tmp_path / gmail.STATE_FILE).read_text())
    assert state["last_uid"] == 3 and "held" not in state


def test_inbox_check_spares_the_first_download_mirror(conn: FakeConn, tmp_path: Path) -> None:
    # During a first download a message can be in the INBOX mirror before
    # All Mail (and so the check's answer) reaches it: it stays in the inbox.
    _pulled(tmp_path, 3)
    conn.responses = {"UIDVALIDITY": [b"7"], "UIDNEXT": [b"9"], "HIGHESTMODSEQ": [b"5"]}
    (tmp_path / gmail.STATE_FILE).write_text('{"uidvalidity": 7, "last_uid": 3, "modseq": 5}')
    nm = FakeNM(tmp_path, {"new@x", "old@x"}, inbox={"new@x", "old@x"}, mirrored={"new@x"})
    (tmp_path / gmail.FIRST_DOWNLOAD).touch()
    gmail.LabelSync(ACCOUNT, nm, "pw").run()  # type: ignore[arg-type]
    assert _ops(nm) == {'id:"old@x"': ([], ["inbox"])}


def test_labels_wait_while_local_changes_are_queued(conn: FakeConn, tmp_path: Path) -> None:
    # Found on a live account: a label pass between queueing an archive and
    # applying it read the old state back and put the message in the inbox.
    _pulled(tmp_path, 1)
    conn.responses = {"UIDVALIDITY": [b"7"], "UIDNEXT": [b"2"], "HIGHESTMODSEQ": [b"9"]}
    state = json.dumps(json.loads(CHECKED_NOW) | {"last_uid": 0, "modseq": 5})
    (tmp_path / gmail.STATE_FILE).write_text(state)
    conn.fetch_data = _labels(1, "m1@x", '"\\\\Inbox"')
    nm = FakeNM(tmp_path, {"m1@x"})
    queued = [True]
    gmail.LabelSync(ACCOUNT, nm, "pw", busy=lambda: queued[0]).run()  # type: ignore[arg-type]
    assert _ops(nm) == {}
    assert (tmp_path / gmail.STATE_FILE).read_text() == state  # read again next time
    queued[0] = False
    gmail.LabelSync(ACCOUNT, nm, "pw", busy=lambda: queued[0]).run()  # type: ignore[arg-type]
    assert _ops(nm) == {'id:"m1@x"': (["inbox"], [])}


# --- on a real connection: refusals, and connections that end ---


class Wired:
    """LabelSync and the small server, with a notmuch that keeps its tags."""

    def __init__(self, tmp_path: Path, messages: int):
        self.gmail = FakeGmail()
        self.nm = TaggedNM(tmp_path)
        server = Server("127.0.0.1", self.gmail.port, "none", "me@gmail.com")
        self.account = dataclasses.replace(ACCOUNT, imap=server)
        self.state_file = tmp_path / gmail.STATE_FILE
        for uid in range(1, messages + 1):
            self.arrives(uid, "\\Inbox")

    def arrives(self, uid: int, *labels: str, header: str = "") -> None:
        self.gmail.put(uid, *labels, header=header)
        _pulled(self.nm.mail_dir, uid)
        for n, message in self.gmail.messages.items():
            file = _stored(self.nm.mail_dir, n, message.header)
        if name := id_of_file(file):
            self.nm.tags.setdefault(name, set())

    def sync(self) -> list[str]:
        gmail.LabelSync(self.account, self.nm, "pw").run()  # type: ignore[arg-type]
        return self.gmail.fetched()

    def state(self) -> dict:
        return json.loads(self.state_file.read_text())

    def held(self) -> list[int]:
        return sorted(int(uid) for uid in self.state().get("held", {}))

    def connections(self) -> int:
        """Those since the last call."""
        n, self.gmail.connections = self.gmail.connections, 0
        return n

    def later(self, seconds: float = gmail.INBOX_CHECK_EVERY + 1) -> None:
        """The daily check is due."""
        state = self.state()
        state["all_checked"] = state.get("all_checked", 0) - seconds
        self.state_file.write_text(json.dumps(state))

    def tagged(self, tag: str) -> list[int]:
        """The messages m1, m2, ... with this tag."""
        plain = re.compile(r"m(\d+)@x")
        return sorted(
            int(m[1])
            for name, tags in self.nm.tags.items()
            if tag in tags and (m := plain.fullmatch(name))
        )


class TaggedNM(FakeNM):
    def __init__(self, mail_dir: Path):
        super().__init__(mail_dir, set())
        self.tags: dict[str, set[str]] = {}

    def tag_batch(self, ops):
        for add, remove, query in ops:
            tags = self.tags[query.removeprefix('id:"').removesuffix('"')]
            tags |= set(add)
            tags -= set(remove)

    def search_messages(self, query, offset, limit, include_excluded=True):
        self.local = set(self.tags)
        self.inbox = {m for m, tags in self.tags.items() if "inbox" in tags}
        return super().search_messages(query, offset, limit, include_excluded)


@pytest.fixture
def wired(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Wired:
    connect = imap.connect
    monkeypatch.setattr(gmail, "connect", lambda server, password: connect(server, password, 1))
    return Wired(tmp_path, 8)


def test_one_message_gmail_refuses_costs_only_its_own_labels(
    wired: Wired, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gmail, "MAX_TRIES", 3)
    wired.gmail.refused = {3}
    asked = wired.sync()
    assert asked[:7] == ["1:8", "1:4", "1:2", "3:4", "3:3", "4:4", "5:8"]
    assert wired.tagged("inbox") == [1, 2, 3, 4, 5, 6, 7, 8]  # 3 by the daily check
    assert (wired.state()["last_uid"], wired.held()) == (8, [3])
    assert "all_checked" in wired.state()
    # Changes of the others go on coming, and so does new mail.
    for uid in (2, 3, 4):
        wired.gmail.put(uid, "Work")
    wired.arrives(9, "\\Inbox")
    wired.sync()
    assert wired.tagged("Work") == [2, 4]
    assert wired.tagged("inbox") == [1, 3, 5, 6, 7, 8, 9]
    assert wired.state()["modseq"] == wired.gmail.modseq
    assert wired.sync() == ["3"] and wired.sync() == ["3"]  # only that one
    assert wired.sync() == [] and wired.held() == []


def test_refused_messages_far_apart_are_no_reason_to_stop(
    wired: Wired, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gmail, "MAX_REFUSED", 5)  # in a row: here are nine, never more than four
    wired.gmail.refused = {2, 5, 8}
    wired.sync()
    assert (wired.state()["last_uid"], wired.held()) == (8, [2, 5, 8])


def test_what_gmail_refuses_once_is_asked_for_again(wired: Wired) -> None:
    wired.sync()
    wired.gmail.put(2, "Work")
    wired.arrives(9, "\\Inbox", "Work")
    wired.gmail.refused = {2, 9}
    # New mail first; and a single message twice.
    assert wired.sync() == ["9:9", "9:9", "1:8 changed", "2", "2"]
    assert wired.tagged("Work") == [] and wired.state()["modseq"] == wired.gmail.modseq
    wired.gmail.refused = set()
    assert wired.sync() == ["2", "9"]
    assert wired.tagged("Work") == [2, 9] and 9 in wired.tagged("inbox")
    assert wired.sync() == [] and wired.held() == []


@pytest.mark.parametrize("refused", [set(), {9}])
def test_a_message_whose_labels_change_before_it_is_here_is_still_waited_for(
    wired: Wired, refused: set[int]
) -> None:
    wired.sync()
    wired.arrives(9, "Work")
    del wired.nm.tags["m9@x"]
    wired.sync()
    wired.gmail.put(9, "\\Inbox", "Travel")
    wired.gmail.refused = refused
    wired.sync()
    assert wired.held() == [9]
    wired.sync()
    assert wired.held() == [9]
    wired.nm.tags["m9@x"] = set()
    wired.gmail.refused = set()
    wired.sync()
    assert wired.nm.tags["m9@x"] == {"inbox", "Travel"} and wired.held() == []


@pytest.mark.parametrize(
    ("header", "from_gmail", "name"),
    [
        # Gmail reads no Message-ID in it, or no more than that it has one odd byte.
        ("References: <a@b\r\nc>\r\nMessage-ID: <nine@x>", "", "nine@x"),
        ("Message-ID: <n\u00fdne@x>", "Message-ID: <n\ufffdne@x>\r\n", "n\u00fdne@x"),
    ],
)
def test_a_message_no_id_leads_to_is_waited_for_like_others(
    wired: Wired, header: str, from_gmail: str, name: str
) -> None:
    box = wired.nm.mail_dir / "[Gmail]" / "All Mail"
    wired.sync()
    wired.arrives(9, "Work", header=header)
    wired.gmail.messages[9].header = from_gmail.encode() or b"\r\n"
    # mbsync could not bring it yet.
    [file] = (box / "cur").glob("*,U=1009:*")
    kept, state = file.read_bytes(), (box / ".mbsyncstate").read_text()
    file.unlink()
    (box / ".mbsyncstate").write_text(state.replace("9 1009 S\n", ""))
    del wired.nm.tags[name]
    wired.sync()
    assert (wired.state()["last_uid"], wired.held()) == (9, [9])
    file.write_bytes(kept)
    (box / ".mbsyncstate").write_text(state)
    wired.nm.tags[name] = set()
    assert wired.sync() == ["9"]
    assert wired.nm.tags[name] == {"Work"} and wired.held() == []
    # Nor is one waited for that is here, but that Gmail names as no message here.
    wired.arrives(10, header="Message-ID: <t\u00fdn@x>")
    wired.gmail.messages[10].header = "Message-ID: <other\ufffd@x>\r\n".encode()
    wired.sync()
    assert wired.held() == []


def test_half_an_answer_before_a_refusal_is_not_taken_for_the_next_one(wired: Wired) -> None:
    wired.sync()
    wired.later()
    wired.gmail.put(2, "Work")  # archived
    wired.gmail.put(3, "Work")
    wired.gmail.refused = {3}
    wired.arrives(9, "\\Inbox")
    wired.sync()
    assert wired.tagged("inbox") == [1, 4, 5, 6, 7, 8, 9]  # 3 by the Inbox check
    assert wired.tagged("Work") == [2]
    # And each message comes once, not with every half it was in.
    labels = gmail.LabelSync(wired.account, wired.nm, "pw")  # type: ignore[arg-type]
    labels._open("All Mail")
    got = labels._ask(range(1, 10), "(UID BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])")
    assert [uid for uid, _, _ in got] == [1, 2, 4, 5, 6, 7, 8, 9]
    labels._conn.logout()


def test_one_message_at_which_the_connection_ends_costs_only_its_own_labels(
    wired: Wired, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gmail, "FETCH_BATCH", 4)
    wired.gmail.ends_at = 6  # each time
    # Looked for at once, each time over another connection; and its id is asked for.
    assert wired.sync() == ["1:4", "5:8", "5:6", "5:5", "6:6", "7:8", "6"]
    assert wired.connections() == 1 + 4
    assert wired.tagged("inbox") == list(range(1, 9))  # 6 is named by its file
    assert (wired.state()["last_uid"], wired.held()) == (8, [6])
    # Then it comes after all else, and is given up sooner than one that is refused.
    monkeypatch.setattr(gmail, "MAX_TRIES", 3 * gmail.LOST)
    wired.gmail.put(1, "Work")
    wired.arrives(9, "\\Inbox")
    assert wired.sync() == ["9:9", "1:8 changed", "1", "6"]
    assert wired.tagged("Work") == [1] and wired.tagged("inbox") == list(range(2, 10))
    assert [wired.sync() for _ in range(3)] == [["6"], ["6"], []]
    assert wired.state().keys() == {"uidvalidity", "last_uid", "modseq", "labels", "all_checked"}
    # A new change is a new try.
    wired.gmail.put(6, "Travel")
    wired.gmail.ends_at = 0
    assert wired.sync() == ["1:9 changed", "6"] and wired.tagged("Travel") == [6]


def test_gmail_that_does_not_let_us_in_again_holds_up_no_new_mail(wired: Wired) -> None:
    wired.sync()
    for uid in range(9, 17):
        wired.arrives(uid, "\\Inbox")
    wired.gmail.ends_at = 14
    wired.gmail.lets_in = 1
    assert wired.sync() == ["9:16"]
    assert (wired.state()["last_uid"], wired.held()) == (16, list(range(9, 17)))
    wired.arrives(17, "\\Inbox")
    wired.gmail.lets_in = 1
    assert wired.sync() == ["17:17", "1:16 changed", "9,10,11,12,13,14,15,16"]
    assert wired.tagged("inbox") == [*range(1, 9), 17]
    wired.gmail.lets_in = 1
    assert wired.sync() == ["9", "10", "11", "12", "13", "14"]
    assert wired.tagged("inbox") == [*range(1, 14), 17]
    wired.gmail.lets_in = 1
    assert wired.sync() == ["15", "16", "14"]  # the one that it ended at comes last
    assert wired.tagged("inbox") == [*range(1, 14), 15, 16, 17] and wired.held() == [14]


def test_a_timeout_is_a_lost_connection(wired: Wired, monkeypatch: pytest.MonkeyPatch) -> None:
    connect = imap.connect
    monkeypatch.setattr(gmail, "connect", lambda server, password: connect(server, password, 0.3))
    wired.gmail.ends_at, wired.gmail.hangs = 6, True
    # A late answer would be taken for that to the next question: there is none.
    assert wired.sync() == ["1:8", "1:4", "5:8", "5:6", "5:5", "6:6", "7:8", "6"]
    assert wired.connections() == 1 + 5
    assert wired.tagged("inbox") == list(range(1, 9)) and wired.held() == [6]
    # It counts for more, as it takes longer.
    labels = gmail.LabelSync(wired.account, wired.nm, "pw")  # type: ignore[arg-type]
    labels._validity = 7
    assert [labels._reopen(waited) for waited in (0.5, 20.1, 61)] == [10, 30, 70]
    assert labels._lost == 11 and not labels._stopped
    labels._reopen(95)
    assert labels._stopped


def test_new_mail_is_not_missed_for_one_lost_connection(wired: Wired) -> None:
    wired.sync()
    wired.arrives(9, "\\Inbox")
    wired.gmail.ends_at = 9
    assert wired.sync() == ["9:9", "9:9", "1:8 changed"]
    assert wired.held() == [9]
    wired.gmail.ends_at = 0
    wired.sync()
    assert 9 in wired.tagged("inbox") and not {"held", "alone"} & wired.state().keys()


@pytest.mark.parametrize("what", ["ends_at", "refused"])
def test_one_new_message_comes_with_its_sync_though_something_failed_once(
    wired: Wired, what: str
) -> None:
    wired.sync()
    wired.arrives(9, "\\Inbox")
    wired.gmail.once = True
    setattr(wired.gmail, what, 9 if what == "ends_at" else {9})
    assert wired.sync() == ["9:9", "9:9", "1:8 changed"]
    assert 9 in wired.tagged("inbox") and not {"held", "alone"} & wired.state().keys()


def test_good_messages_that_a_lost_connection_cut_off_are_not_read_one_by_one(
    wired: Wired, monkeypatch: pytest.MonkeyPatch
) -> None:
    """500 of them took more than a minute, and held up the tags of new mail."""
    wired.sync()
    for uid in range(9, 41):
        wired.arrives(uid, "\\Inbox")
    wired.gmail.ends_at, wired.gmail.once, wired.gmail.lets_in = 20, True, 1
    assert wired.sync() == ["9:40"] and wired.held() == list(range(9, 41))
    wired.gmail.lets_in = 100
    wired.arrives(41, "\\Inbox")
    monkeypatch.setattr(gmail, "ALONE_FOR", -1)  # no time for them
    assert wired.sync() == ["41:41", "1:40 changed"]
    assert 41 in wired.tagged("inbox") and wired.state()["alone"] == list(range(9, 41))
    monkeypatch.setattr(gmail, "ALONE_FOR", 20)
    wired.sync()
    assert wired.tagged("inbox") == list(range(1, 42))
    assert not {"held", "alone"} & wired.state().keys() and wired.connections() == 1 + 1 + 1 + 1


def test_a_change_during_a_run_with_two_connections_is_seen_by_the_next(wired: Wired) -> None:
    """The second one's HIGHESTMODSEQ has it, but this run did not ask for it."""
    wired.sync()
    wired.gmail.put(2, "Work")
    wired.gmail.ends_at, wired.gmail.once = 2, True
    answer = wired.gmail.answer

    def change(command: str) -> tuple[bytes, str]:
        if command.startswith("UID FETCH 2 "):
            wired.gmail.answer = answer  # type: ignore[method-assign]
            wired.gmail.put(3, "Travel")
        return answer(command)

    wired.gmail.answer = change  # type: ignore[method-assign]
    assert wired.sync() == ["1:8 changed", "2", "2"] and wired.tagged("Work") == [2]
    wired.sync()
    assert wired.tagged("Travel") == [3]


def test_new_mail_behind_a_lost_batch_is_read_by_the_next_run(
    wired: Wired, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gmail, "FETCH_BATCH", 4)
    wired.sync()
    wired.gmail.fetched()
    for uid in range(9, 21):
        wired.arrives(uid, "\\Inbox")
    wired.gmail.ends_at, wired.gmail.once, wired.gmail.lets_in = 10, True, 1
    assert wired.sync() == ["9:12"] and wired.state()["last_uid"] == 12
    wired.gmail.lets_in = 100
    wired.sync()
    assert wired.tagged("inbox") == list(range(1, 21)) and wired.held() == []


def test_refusals_of_one_pass_do_not_end_the_next(
    wired: Wired, monkeypatch: pytest.MonkeyPatch
) -> None:
    wired.sync()
    for uid in (5, 6):
        wired.gmail.put(uid, "Work")
    wired.gmail.refused = {5, 6}
    wired.sync()
    assert wired.state()["alone"] == [5, 6]
    monkeypatch.setattr(gmail, "MAX_REFUSED", 3)
    for uid in (2, 3):
        wired.gmail.put(uid, "Work")
    wired.gmail.refused = {2, 3, 5}
    assert wired.sync() == ["1:8 changed", "2,3", "2", "3", "5", "6"]
    assert wired.tagged("Work") == [6]


def test_a_search_that_ends_the_connection_does_not_end_the_run(wired: Wired) -> None:
    wired.sync()
    wired.gmail.put(5, "Work")
    wired.gmail.refused = {5}
    wired.sync()
    wired.gmail.refused = set()
    wired.gmail.deaf_to = "UID SEARCH"
    wired.later()
    wired.connections()
    assert wired.sync() == ["5"] and wired.connections() == 2
    assert wired.tagged("Work") == [5] and wired.tagged("inbox") == [1, 2, 3, 4, 6, 7, 8]


def test_a_message_that_is_gone_while_its_labels_change_is_waited_for(wired: Wired) -> None:
    """As the copy in INBOX during a first download, or a folder made anew."""
    wired.sync()
    tags = wired.nm.tags.pop("m5@x")
    wired.gmail.put(5, "Work")
    wired.sync()
    assert wired.held() == [5]
    wired.nm.tags["m5@x"] = tags
    wired.sync()
    assert wired.tagged("Work") == [5] and wired.held() == []


def test_a_lost_connection_counts_only_where_it_was_lost(wired: Wired) -> None:
    del wired.nm.tags["m3@x"]
    wired.sync()
    wired.gmail.ends_at = 3
    wired.sync()
    assert wired.state()["held"] == {"3": 1 + gmail.LOST} and wired.state()["alone"] == [3]
    wired.gmail.ends_at = 0
    wired.sync()  # answered, but still not here
    assert wired.state()["held"] == {"3": 2 + gmail.LOST} and "alone" not in wired.state()
    wired.gmail.deaf_to = "UID SEARCH"
    wired.later()
    assert wired.sync() == ["3"]
    assert wired.state()["held"] == {"3": 3 + gmail.LOST} and "alone" not in wired.state()


def test_an_outage_is_not_the_fault_of_a_message(wired: Wired) -> None:
    for uid in (3, 4, 5):
        del wired.nm.tags[f"m{uid}@x"]
    wired.sync()
    wired.gmail.put(1, "Work")
    wired.arrives(9, "\\Inbox")
    before = wired.state()
    wired.gmail.deaf_to = "UID FETCH"
    with pytest.raises(imaplib.IMAP4.abort):  # the worker tries again with the next sync
        wired.sync()
    assert wired.state() == before
    wired.gmail.deaf_to = "never"
    for uid in (3, 4, 5):
        wired.nm.tags[f"m{uid}@x"] = set()
    wired.sync()
    assert wired.tagged("inbox") == list(range(2, 10)) and wired.held() == []


def test_all_mail_made_anew_during_a_run_ends_it(wired: Wired) -> None:
    """Over the next connection the numbers mean other messages."""
    labels = gmail.LabelSync(wired.account, wired.nm, "pw")  # type: ignore[arg-type]
    labels._validity = 6
    labels._reopen(0)
    with pytest.raises(gmail._Cut):
        list(labels._ask([1], "(UID X-GM-LABELS)"))


def test_the_inbox_is_not_compared_with_a_folder_made_anew_during_the_run(wired: Wired) -> None:
    wired.sync()
    wired.gmail.put(2, "Work")
    wired.gmail.ends_at, wired.gmail.once = 2, True
    wired.later()
    answer = wired.gmail.answer

    def anew(command: str) -> tuple[bytes, str]:
        if command.startswith("UID FETCH 2 "):
            wired.gmail.answer = answer  # type: ignore[method-assign]
            wired.gmail.validity = 8
            for uid in range(1, 9):
                wired.gmail.messages[uid].labels = ()
        return answer(command)

    wired.gmail.answer = anew  # type: ignore[method-assign]
    wired.sync()
    assert wired.tagged("inbox") == list(range(1, 9)) and wired.state()["uidvalidity"] == 7


def test_a_step_back_to_an_older_version_is_noticed(wired: Wired) -> None:
    """It checks the inbox without the messages that it cannot find."""
    wired.sync()
    wired.nm.tags["m4@x"].discard("inbox")
    wired.sync()
    assert 4 not in wired.tagged("inbox")  # a day has not passed
    wired.state_file.write_text(json.dumps(wired.state() | {"inbox_checked": time.time()}))
    wired.sync()
    assert 4 in wired.tagged("inbox") and "inbox_checked" not in wired.state()


def test_what_an_older_version_waited_for_is_read(wired: Wired) -> None:
    state = {"uidvalidity": 7, "last_uid": 2, "modseq": wired.gmail.modseq}
    wired.state_file.write_text(json.dumps(state | {"held": {"uid": 3, "since": 1.0}}))
    wired.sync()
    assert wired.tagged("inbox") == list(range(1, 9)) and "held" not in wired.state()


def test_progress_is_shown_only_for_much(wired: Wired, monkeypatch: pytest.MonkeyPatch) -> None:
    for batch, seen in ((500, []), (3, [(3, 8), (6, 8), (8, 8)])):
        monkeypatch.setattr(gmail, "FETCH_BATCH", batch)
        wired.state_file.unlink(missing_ok=True)
        calls: list[tuple[int, int]] = []
        gmail.LabelSync(
            wired.account,
            wired.nm,  # type: ignore[arg-type]
            "pw",
            on_progress=lambda *c, calls=calls: calls.append(c),
        ).run()
        assert calls == seen


def test_one_message_does_not_hold_up_the_changes_of_others(wired: Wired) -> None:
    wired.sync()
    wired.gmail.ends_at = 6  # from now on, each time
    for uid in range(1, 8):
        wired.gmail.put(uid, "Work")
    assert wired.sync()[:2] == ["1:8 changed", "1,2,3,4,5,6,7"]
    assert wired.state()["modseq"] == wired.gmail.modseq
    assert wired.tagged("Work") == [1, 2, 3, 4, 5, 7] and wired.held() == [6]


def test_gmail_that_cannot_say_what_changed_holds_up_no_new_mail(
    wired: Wired, monkeypatch: pytest.MonkeyPatch
) -> None:
    wired.sync()
    wired.gmail.ends_at, wired.gmail.numbers_too = 2, True
    wired.gmail.put(2, "Work")
    wired.gmail.put(5, "Work")
    wired.sync()  # it is found here, too, and the others are read
    assert wired.tagged("Work") == [5] and wired.held() == [2]
    assert wired.state()["modseq"] == wired.gmail.modseq
    # Where that does not come to an end, it is not tried for ever.
    monkeypatch.setattr(gmail, "MAX_LOST", 2)
    before = wired.state()["modseq"]
    wired.gmail.put(2, "Travel")
    wired.gmail.put(8, "Travel")
    for tries in range(1, gmail.MAX_UNLISTED + 1):
        wired.arrives(8 + tries, "\\Inbox")
        wired.sync()
        assert 8 + tries in wired.tagged("inbox")
        assert (wired.state()["unlisted"], wired.state()["modseq"]) == (tries, before)
    wired.sync()
    assert "unlisted" not in wired.state() and wired.state()["modseq"] == wired.gmail.modseq


def test_changes_that_were_not_asked_for_are_not_given_up(
    wired: Wired, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gmail, "MAX_LOST", 0)
    monkeypatch.setattr(gmail, "MAX_UNLISTED", 0)
    wired.sync()
    wired.gmail.put(5, "Work")
    wired.arrives(9, "\\Inbox")
    wired.gmail.ends_at = 9
    assert wired.sync() == ["9:9"] and "unlisted" not in wired.state()
    assert wired.sync() == ["1:9 changed", "5", "9"] and wired.tagged("Work") == [5]


def test_refused_messages_on_the_list_do_not_hold_up_others(
    wired: Wired, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each pass may meet as many refusals as before."""
    wired.gmail.refused = {1, 2, 3, 4}
    wired.sync()
    assert wired.held() == [1, 2, 3, 4]
    monkeypatch.setattr(gmail, "MAX_REFUSED", 4)
    wired.arrives(9, "Work")
    wired.arrives(10, "\\Inbox", "Work")
    wired.gmail.refused |= {9}
    wired.gmail.put(8, "Work")
    wired.sync()
    assert wired.tagged("Work") == [8, 10] and 10 in wired.tagged("inbox")
    wired.gmail.refused = {1, 2, 3, 4}
    wired.sync()
    assert wired.tagged("Work") == [8, 9, 10] and wired.held() == [1, 2, 3, 4]


def test_many_refused_messages_do_not_hold_up_the_changes_of_others(
    wired: Wired, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gmail, "MAX_REFUSED", 5)
    wired.sync()
    for uid in range(1, 9):
        wired.gmail.put(uid, "Work")
    wired.gmail.refused = {1, 2, 3, 4}
    for _ in range(3):
        wired.sync()
    assert wired.tagged("Work") == [5, 6, 7, 8] and wired.held() == [1, 2, 3, 4]


def test_a_message_that_is_gone_at_gmail_is_not_waited_for(wired: Wired) -> None:
    wired.gmail.refused = {2, 3}
    wired.sync()
    del wired.gmail.messages[2], wired.gmail.messages[3]
    assert wired.sync() == ["2", "3"]
    assert not {"held", "alone"} & wired.state().keys()


def test_what_was_read_for_a_change_is_not_read_for_the_inbox(wired: Wired) -> None:
    wired.gmail.put(2, "Work")
    wired.sync()
    wired.gmail.put(2, "\\Inbox")
    wired.later()
    assert wired.sync() == ["1:8 changed", "2"]


def test_a_number_gmail_does_not_name_is_a_change(wired: Wired) -> None:
    wired.sync()
    wired.gmail.refused, wired.gmail.numbers_too = {2}, True
    wired.gmail.put(2, "Work")
    wired.sync()
    assert wired.held() == [2]
    wired.gmail.refused = set()
    wired.sync()
    assert wired.tagged("Work") == [2]


def test_gmail_refusing_everything_is_asked_again_with_the_next_sync(
    wired: Wired, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gmail, "MAX_REFUSED", 5)
    wired.gmail.refused = set(range(1, 9))
    assert wired.sync()[:6] == ["1:8", "1:4", "1:2", "1:1", "2:2", "3:4"]
    assert (wired.state()["last_uid"], wired.held()) == (2, [1, 2])
    wired.gmail.refused = set()
    for uid in range(1, 9):
        wired.gmail.put(uid, "\\Inbox", "Work")
    assert wired.sync() == ["3:8", "1:2 changed", "1", "2"]
    assert wired.tagged("Work") == list(range(1, 9)) and wired.held() == []


def test_numbers_of_another_uidvalidity_say_nothing_of_the_inbox(wired: Wired) -> None:
    """All Mail made anew, with higher numbers; mbsync has not gone through it."""
    wired.sync()
    state = wired.nm.mail_dir / "[Gmail]" / "All Mail" / ".mbsyncstate"
    state.write_text(state.read_text().replace("FarUidValidity 7", "FarUidValidity 6"))
    wired.gmail.messages = {uid + 4: m for uid, m in wired.gmail.messages.items()}
    wired.later()
    wired.sync()
    assert wired.tagged("inbox") == list(range(1, 9))


def test_labels_gone_at_gmail_go_here_also_when_all_mail_is_read_anew(
    wired: Wired, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gmail, "FETCH_BATCH", 2)
    wired.state_file.write_text('{"uidvalidity": 6, "last_uid": 8, "labels": ["Gone"]}')
    wired.nm.tags["m1@x"] = {"Gone", "note"}
    wired.gmail.ends_at = 3
    wired.sync()
    assert wired.nm.tags["m1@x"] == {"inbox", "note"}


def test_a_clock_that_was_ahead_does_not_put_off_the_daily_check(wired: Wired) -> None:
    wired.sync()
    wired.nm.tags["m5@x"].clear()
    wired.later(-30 * 86400)
    wired.sync()
    assert 5 in wired.tagged("inbox")


@pytest.mark.parametrize("damaged", [b"", b'{"uidvalidity": 7, "la', b"[]", b"\xff\xfe"])
def test_a_damaged_state_file_means_from_the_start(wired: Wired, damaged: bytes) -> None:
    wired.state_file.write_bytes(damaged)
    wired.sync()
    assert wired.tagged("inbox") == list(range(1, 9))


def test_the_daily_check_does_not_repeat_for_what_gmail_does_not_answer(
    wired: Wired, monkeypatch: pytest.MonkeyPatch
) -> None:
    wired.sync()
    [second] = (wired.nm.mail_dir / "[Gmail]" / "All Mail" / "cur").glob("*,U=1002:*")
    wired.nm.renamed = [str(second)]
    wired.gmail.ends_at = 2
    monkeypatch.setattr(gmail, "MAX_TRIES", 2 * gmail.LOST - 1)
    wired.later()
    assert [wired.sync() for _ in range(3)] == [["2", "2"], ["2"], []]
    wired.gmail.ends_at, wired.gmail.refused = 0, {2}
    # Nor does it begin to count anew with each day.
    wired.state_file.write_text(json.dumps(wired.state() | {"held": {"2": 5}}))
    wired.later()
    assert wired.sync() == ["2", "2"] and wired.state()["held"] == {"2": 6}
    monkeypatch.setattr(gmail, "MAX_TRIES", 1)
    wired.state_file.write_text(json.dumps(wired.state() | {"held": {}}))
    wired.later()
    assert [wired.sync() for _ in range(3)] == [["2", "2"], ["2"], []]


def test_the_daily_check_reads_the_others_when_the_connection_ends_at_one(wired: Wired) -> None:
    """Their labels would be wrong for good: the same check comes to the same end each day."""
    wired.sync()
    long_ids = {uid: f"{uid}{LONG}" for uid in (9, 10, 11)}
    for uid, mid in long_ids.items():
        wired.arrives(uid, "Work", header=f"Message-ID: <{mid}>")
        wired.nm.tags[stored_id(mid)].add("inbox")  # as 1.7.0 left them
    files = (wired.nm.mail_dir / "[Gmail]" / "All Mail" / "cur").glob("*,U=10*")
    wired.nm.renamed = [str(f) for f in files if int(f.name.split("=")[1][:4]) > 1008]
    state = wired.state() | {"last_uid": 11, "modseq": wired.gmail.modseq}
    wired.state_file.write_text(json.dumps(state))
    wired.later()
    wired.gmail.ends_at = 10
    wired.sync()
    tags = [wired.nm.tags[stored_id(mid)] for mid in long_ids.values()]
    assert tags == [{"Work"}, {"inbox"}, {"Work"}]


def test_the_ids_of_a_large_inbox_are_read_in_more_than_one_run(
    wired: Wired, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gmail, "ID_BATCH", 3)
    monkeypatch.setattr(gmail, "MAX_LOST", 1)
    wired.sync()
    (wired.nm.mail_dir / gmail.INBOX_CACHE).unlink()
    wired.nm.tags["archived@x"] = {"inbox"}
    wired.gmail.ends_at = 2
    wired.later()
    assert wired.sync() == ["1,2,3", "1", "2,3"]
    assert "inbox" in wired.nm.tags["archived@x"]
    assert wired.sync() == ["4,5,6", "7,8"]
    assert "inbox" not in wired.nm.tags["archived@x"]
    assert wired.tagged("inbox") == list(range(1, 9))


def test_a_refused_message_that_is_here_keeps_its_inbox_tag(wired: Wired) -> None:
    """It is in Gmail's Inbox, but for now nothing says which one it is."""
    wired.sync()
    (wired.nm.mail_dir / gmail.INBOX_CACHE).unlink()
    wired.nm.tags["archived@x"] = {"inbox"}
    wired.gmail.refused = {2}
    [second] = (wired.nm.mail_dir / "[Gmail]" / "All Mail" / "cur").glob("*,U=1002:*")
    second.unlink()  # as while it is being renamed
    wired.later()
    wired.sync()
    assert wired.tagged("inbox") == list(range(1, 9))
    assert "inbox" in wired.nm.tags["archived@x"]  # not checked at all, so again soon
    # One that mbsync could not bring either is no reason to skip the check.
    state = second.parent.parent / ".mbsyncstate"
    state.write_text(state.read_text().replace("2 1002 S\n", ""))
    del wired.nm.tags["m2@x"]
    wired.sync()
    assert "inbox" not in wired.nm.tags["archived@x"]
    assert wired.tagged("inbox") == [1, 3, 4, 5, 6, 7, 8]


def test_an_id_no_query_can_name_does_not_stop_the_others(wired: Wired) -> None:
    """A line break, from an encoded word; notmuch keeps it in the id."""
    odd = "Message-ID: =?us-ascii?Q?=3C\u00fd=0Ab@x=3E?="
    wired.nm.tags["\u00fd\nb@x"] = {"inbox"}
    wired.nm.tags["archived@x"] = {"inbox"}
    wired.gmail.put(9, "\\Inbox", header=odd)
    wired.gmail.put(10, "\\Inbox", header="Message-ID: <\ufffd\ufffdb@x>")
    _pulled(wired.nm.mail_dir, 10)
    wired.sync()
    assert wired.tagged("inbox") == list(range(1, 9))
    assert wired.nm.tags["archived@x"] == set() and wired.nm.tags["\u00fd\nb@x"] == {"inbox"}


def test_files_name_the_inbox_when_gmail_refuses_too_much(
    wired: Wired, monkeypatch: pytest.MonkeyPatch
) -> None:
    wired.sync()
    (wired.nm.mail_dir / gmail.INBOX_CACHE).unlink()
    wired.nm.tags["archived@x"] = {"inbox"}
    wired.gmail.refused = set(range(1, 9))
    monkeypatch.setattr(gmail, "MAX_REFUSED", 3)
    wired.later()
    wired.sync()
    assert wired.tagged("inbox") == list(range(1, 9))
    assert "inbox" not in wired.nm.tags["archived@x"] and wired.state()["all_checked"] > 1e9
    # Without the file of one that was not even asked for, nothing is taken away.
    (wired.nm.mail_dir / gmail.INBOX_CACHE).unlink()
    wired.nm.tags["archived@x"] = {"inbox"}
    [eighth] = (wired.nm.mail_dir / "[Gmail]" / "All Mail" / "cur").glob("*,U=1008:*")
    eighth.unlink()
    wired.later()
    wired.sync()
    assert 8 in wired.tagged("inbox") and "inbox" in wired.nm.tags["archived@x"]


def test_no_answer_to_the_search_for_the_inbox(wired: Wired) -> None:
    wired.gmail.deaf_to, wired.gmail.hangs = "UID SEARCH", True
    state = {"uidvalidity": 7, "held": {"3": 1}, "alone": [3]}
    wired.state_file.write_text(json.dumps(state))
    assert wired.sync() == ["1:8", "3"]
    assert wired.tagged("inbox") == list(range(1, 9))  # what was read before counts
    assert wired.state()["last_uid"] == 8 and "all_checked" not in wired.state()


def test_a_select_gmail_refuses_does_not_end_the_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    def refused(self: gmail.LabelSync) -> None:
        raise imaplib.IMAP4.error("SELECT command error: BAD")

    monkeypatch.setattr(gmail.LabelSync, "run", refused)
    monkeypatch.setattr(gmail.LabelSync, "__init__", lambda *args, **options: None)
    sync.AccountWorker._gmail_labels(MagicMock())


@pytest.mark.parametrize("label", ["Work", "UID 3"])
def test_ids_that_an_older_version_misread_are_asked_for_again(
    wired: Wired, monkeypatch: pytest.MonkeyPatch, label: str
) -> None:
    wired.arrives(9, "\\Inbox", header="Message-ID: <two  blanks@x>")
    wired.gmail.put(5, label)
    # As 1.7.0 left them. It could take a label for a number: 3 is 5 here, which was archived.
    state = {"uidvalidity": 7, "last_uid": 9, "modseq": wired.gmail.modseq, "labels": [label]}
    wired.state_file.write_text(json.dumps(state))
    cache = {str(uid): f"m{uid}@x" for uid in range(1, 9)} | {"9": "twoblanks@x"}
    cache["3"] = "m5@x" if label == "UID 3" else "m3@x"
    (wired.nm.mail_dir / gmail.INBOX_CACHE).write_text(json.dumps(cache))
    if label == "Work":
        assert wired.sync() == ["9"]
    else:
        monkeypatch.setattr(gmail, "ID_BATCH", 4)  # and only once, also where it takes more runs
        monkeypatch.setattr(gmail, "MAX_LOST", 0)
        wired.gmail.ends_at = 3
        assert wired.sync() == ["1,2,3,4"]
        assert wired.sync() == ["6,7,8,9"]
    assert wired.tagged("inbox") == [1, 2, 3, 4, 6, 7, 8]
    assert wired.nm.tags["two blanks@x"] == {"inbox"}


def test_the_id_of_a_message_that_comes_late_is_asked_for_again(wired: Wired) -> None:
    tags = wired.nm.tags.pop("m5@x")
    wired.sync()
    cache = json.loads((wired.nm.mail_dir / gmail.INBOX_CACHE).read_text()) | {"5": "other@x"}
    (wired.nm.mail_dir / gmail.INBOX_CACHE).write_text(json.dumps(cache))
    wired.nm.tags["m5@x"] = tags
    wired.state_file.write_text(json.dumps(wired.state() | {"held": {}}))
    wired.later()
    assert wired.sync() == ["5"] and wired.tagged("inbox") == list(range(1, 9))


@pytest.mark.parametrize(
    "header",
    [
        "Message-ID: =?us-ascii?Q?=3Ca=0Ab@x=3E?=",
        "Message-ID: <\\ud800@x> =?us-ascii?Q?a?=",
        "Message-ID: =?utf-7?Q?=3C+2AA-@x=3E?=",
        "Message-ID: =?a\0b?Q?x?= <y@x>",
    ],
)
def test_one_odd_message_id_does_not_end_the_pass_for_all(wired: Wired, header: str) -> None:
    """Any sender can write these. The pass ended with an exception, each time."""
    wired.arrives(9, "\\Inbox", header=header)
    wired.sync()
    assert wired.tagged("inbox") == list(range(1, 9))
    assert wired.state()["last_uid"] == 9 and "all_checked" in wired.state()


def test_a_long_id_leaves_the_inbox_also_during_the_first_download(
    conn: FakeConn, tmp_path: Path
) -> None:
    _pulled(tmp_path, 1)
    conn.responses = {"UIDVALIDITY": [b"7"], "UIDNEXT": [b"2"], "HIGHESTMODSEQ": [b"5"]}
    conn.fetch_data = _labels(1, LONG, "Work")
    (tmp_path / gmail.STATE_FILE).write_text(CHECKED_NOW)
    (tmp_path / gmail.FIRST_DOWNLOAD).touch()
    nm = FakeNM(tmp_path, {HASHED}, {HASHED})
    gmail.LabelSync(ACCOUNT, nm, "pw").run()  # type: ignore[arg-type]
    assert _ops(nm) == {f'id:"{HASHED}"': (["Work"], ["inbox"])}


# Measured against notmuch 0.39 (2026-12-07): the id it stores for each header.
@pytest.mark.parametrize(
    ("header", "expected"),
    [
        (b"Message-ID: <plain@x>", "plain@x"),
        (b"Message-ID: bare@x", "bare@x"),
        (b"Message-ID:\r\n <folded@x>", "folded@x"),
        (b"Message-ID: < sp ace@x >", "space@x"),
        (b"Message-ID: (comment) <c@x>", "c@x"),
        (b"Message-Id: <case@x> trailing", "case@x"),
        (b"Message-ID: bare with space@x", "bare with space@x"),
        (b"X-Other: 1", None),
        (b"Message-ID: <a@x> <b@x>", "a@x"),
        (b"Message-ID: <unterminated@x", "unterminated@x"),
        (b"Message-ID: text <after@x>", "after@x"),
        (b"Message-ID: (a (nested\\)) <\\> comment) <(c)n@x>", "n@x"),
        (b"Message-ID : <space-before-the-colon@x>", "space-before-the-colon@x"),
        (b"Message-ID: <>", "<>"),
        (b"Message-ID: <1>", "<1>"),
        (b"Message-ID: <12>", "12"),
        (b"Message-ID: <two  blanks\t@x>", "two blanks@x"),
        (b"Message-ID: bare,  two\tblanks", "bare,  two\tblanks"),
        (b"Message-ID: =?us-ascii?Q?=3Cencoded=40x=3E?=", "encoded@x"),
        (b"Message-ID: =?nonsense?Q?x?= <y@x>", "y@x"),
    ],
)
def test_message_ids_match_what_notmuch_stores(header: bytes, expected: str | None) -> None:
    assert gmail._message_id(header + b"\r\n\r\n") == expected


def test_restore_relabels_when_not_in_trash(conn: FakeConn) -> None:
    client = imap.WriteClient(ACCOUNT.imap, "pw", ALL)
    assert client.gmail_restore(["[Gmail]/Trash"], "a@x") == imap.Outcome.DONE
    assert ("STORE", "10", "+X-GM-LABELS", "(\\Inbox)") in conn.calls


def _real_imaplib(sent: list) -> imaplib.IMAP4:
    """imaplib's own command building with no server behind it: Python 3.15
    validates and rewrites UID FETCH/STORE/COPY arguments itself."""
    conn = imaplib.IMAP4.__new__(imaplib.IMAP4)
    conn.state = "SELECTED"
    conn._encoding = "ascii"
    conn.untagged_responses = {}

    def simple(*args):  # type: ignore[no-untyped-def]
        sent.append(
            " ".join(a.decode() if isinstance(a, bytes) else str(a) for a in args if a is not None)
        )
        return "OK", [None]

    conn._simple_command = simple  # type: ignore[method-assign]
    conn._untagged_response = lambda typ, dat, name: (typ, [None])  # type: ignore[method-assign]
    return conn


def test_label_fetch_with_changedsince_works_with_this_pythons_imaplib(tmp_path: Path) -> None:
    """Python 3.15's imaplib takes exactly two arguments for UID FETCH; the
    CHANGEDSINCE modifier as a third crashed every label pass (live,
    2026-12-07, image on Python 3.15)."""
    sent: list[str] = []
    labels = gmail.LabelSync(ACCOUNT, FakeNM(tmp_path, set()), "pw")  # type: ignore[arg-type]
    labels._conn = _real_imaplib(sent)
    list(labels._ask(range(1, 6), "(UID) (CHANGEDSINCE 7)"))
    assert sent == ["UID FETCH 1:5 (UID) (CHANGEDSINCE 7)"]


def test_gmail_writes_go_out_unchanged_through_this_pythons_imaplib() -> None:
    """Quoted mailbox names and parenthesised label lists must reach the wire
    as written, whatever imaplib does to arguments."""
    sent: list[str] = []
    conn = _real_imaplib(sent)
    conn.uid("COPY", "42", imap._quote_mailbox("[Gmail]/Trash"))
    conn.uid("STORE", "42", "+X-GM-LABELS", '(\\Inbox "&AMw-zel")')
    conn.uid("STORE", "42", "+FLAGS.SILENT", "(\\Deleted)")
    assert sent == [
        'UID COPY 42 "[Gmail]/Trash"',
        'UID STORE 42 +X-GM-LABELS (\\Inbox "&AMw-zel")',
        "UID STORE 42 +FLAGS.SILENT (\\Deleted)",
    ]
