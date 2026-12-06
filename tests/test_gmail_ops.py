"""Gmail operations against a scripted stand-in for imaplib.

There is no Gmail in CI, so these pin down what metomail *sends*: the IMAP
commands, their arguments and how replies are read. They cannot prove how
Gmail reacts; see the UNVERIFIED notes in metomail/imap.py.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from metomail import gmail, imap
from metomail.accounts import Account, Server


class FakeConn:
    def __init__(
        self,
        folders: dict[str, dict[str, list[bytes]]],
        caps=("IMAP4REV1", "X-GM-EXT-1", "CONDSTORE", "ENABLE"),
    ):
        self.folders = folders  # folder -> message-id -> [uid]
        self.capabilities = caps
        self.selected: str | None = None
        self.calls: list[tuple[Any, ...]] = []
        self.responses: dict[str, list[bytes]] = {}
        self.fetch_data: list[Any] = []
        self.inbox_uids: list[int] = []
        self.id_fetch: list[Any] = []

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
        self.calls.append((command, *args))
        if command == "SEARCH" and args[0] == "X-GM-LABELS":
            return "OK", [b" ".join(str(u).encode() for u in self.inbox_uids)]
        if command == "SEARCH":
            mid = args[1].split("rfc822msgid:")[1].rstrip('"')
            uids = self.folders.get(self.selected or "", {}).get(mid, [])
            return "OK", [b" ".join(uids)]
        if command == "FETCH":
            if "X-GM-LABELS" not in args[1]:
                return "OK", self.id_fetch
            return "OK", self.fetch_data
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
    def __init__(self, mail_dir: Path, local: set[str], inbox: set[str] = frozenset()):
        self.mail_dir = mail_dir
        self.local = set(local)
        self.inbox = set(inbox)
        self.batches: list = []

    def tag_batch(self, ops):
        self.batches.append(ops)

    def search_messages(self, query, offset, limit, include_excluded=True):
        if query == "*":
            return sorted(self.local)
        if query == "tag:inbox":
            return sorted(self.inbox)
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
        '{"uidvalidity": 7, "last_uid": 2, "modseq": 100, "labels": ["Work"], "inbox_checked": 9e99}'
    )
    conn.responses = {"UIDVALIDITY": [b"7"], "UIDNEXT": [b"3"], "HIGHESTMODSEQ": [b"120"]}
    conn.fetch_data = _labels(1, "m1@x", "Personal")
    nm = FakeNM(tmp_path, {"m1@x"})
    gmail.LabelSync(ACCOUNT, nm, "pw").run()  # type: ignore[arg-type]
    fetches = [c for c in conn.calls if c[0] == "FETCH"]
    assert fetches == [
        (
            "FETCH",
            "1:2",
            "(UID X-GM-LABELS BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])",
            "(CHANGEDSINCE 100)",
        )
    ]
    add, remove = _ops(nm)['id:"m1@x"']
    assert add == ["Personal"] and "Work" in remove and "inbox" in remove


def test_cursor_waits_for_messages_not_downloaded(conn: FakeConn, tmp_path: Path) -> None:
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
    assert '"last_uid": 1' in (tmp_path / gmail.STATE_FILE).read_text()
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
    state["inbox_checked"] = 0
    (tmp_path / gmail.STATE_FILE).write_text(json.dumps(state))
    conn.calls.clear()
    gmail.LabelSync(ACCOUNT, nm, "pw").run()  # type: ignore[arg-type]
    assert not [c for c in conn.calls if c[0] == "FETCH" and "X-GM-LABELS" not in c[2]]


def test_restore_relabels_when_not_in_trash(conn: FakeConn) -> None:
    client = imap.WriteClient(ACCOUNT.imap, "pw", ALL)
    assert client.gmail_restore(["[Gmail]/Trash"], "a@x") == imap.Outcome.DONE
    assert ("STORE", "10", "+X-GM-LABELS", "(\\Inbox)") in conn.calls
