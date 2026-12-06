"""Gmail operations against a scripted stand-in for imaplib.

There is no Gmail in CI, so these pin down what metomail *sends*: the IMAP
commands, their arguments and how replies are read. They cannot prove how
Gmail reacts; see the UNVERIFIED notes in metomail/imap.py.
"""

from __future__ import annotations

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
        if command == "SEARCH":
            mid = args[1].split("rfc822msgid:")[1].rstrip('"')
            uids = self.folders.get(self.selected or "", {}).get(mid, [])
            return "OK", [b" ".join(uids)]
        if command == "FETCH":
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


def test_label_import_first_run_then_changes(conn: FakeConn, tmp_path: Path) -> None:
    class NM:
        mail_dir = tmp_path

        def __init__(self) -> None:
            self.batches: list = []
            self.local: set[str] = {"m1@x", "m2@x"}

        def tag_batch(self, ops):
            self.batches.append(ops)

        def search_messages(self, query, offset, limit, include_excluded=True):
            return [m for m in self.local if f'"{m}"' in query]

    nm = NM()
    conn.responses = {"UIDVALIDITY": [b"7"], "UIDNEXT": [b"3"], "HIGHESTMODSEQ": [b"100"]}
    conn.fetch_data = [
        (
            b'1 (UID 1 X-GM-LABELS ("\\\\Inbox" Work) BODY[HEADER.FIELDS (MESSAGE-ID)] {20}',
            b"Message-ID: <m1@x>\r\n\r\n",
        ),
        b")",
        (
            b"2 (UID 2 X-GM-LABELS () BODY[HEADER.FIELDS (MESSAGE-ID)] {20}",
            b"Message-ID: <m2@x>\r\n\r\n",
        ),
        b")",
    ]
    sync = gmail.LabelSync(ACCOUNT, nm, "pw")  # type: ignore[arg-type]
    sync.run()
    assert ("ENABLE", "CONDSTORE") in conn.calls
    applied = {q: (add, rem) for add, rem, q in nm.batches[0]}
    assert applied['id:"m1@x"'] == (["Work"], [])
    assert applied['id:"m2@x"'] == ([], ["Work"])

    # Second run: nothing new, but Gmail reports a label change on UID 1.
    nm.batches.clear()
    conn.calls.clear()
    conn.responses["HIGHESTMODSEQ"] = [b"120"]
    conn.fetch_data = [
        (
            b"1 (UID 1 MODSEQ (119) X-GM-LABELS (Personal) BODY[HEADER.FIELDS (MESSAGE-ID)] {20}",
            b"Message-ID: <m1@x>\r\n\r\n",
        ),
        b")",
    ]
    sync.run()
    fetches = [c for c in conn.calls if c[0] == "FETCH"]
    assert fetches == [
        (
            "FETCH",
            "1:2",
            "(UID X-GM-LABELS BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])",
            "(CHANGEDSINCE 100)",
        )
    ]
    [(add, remove, query)] = nm.batches[0]
    assert (add, query) == (["Personal"], 'id:"m1@x"')
    assert remove == ["Work"]


def test_uidvalidity_change_rescans(conn: FakeConn, tmp_path: Path) -> None:
    class NM:
        mail_dir = tmp_path

        def tag_batch(self, ops):
            pass

        def search_messages(self, query, offset, limit, include_excluded=True):
            return []

    (tmp_path / gmail.STATE_FILE).write_text('{"uidvalidity": 1, "last_uid": 50, "modseq": 9}')
    conn.responses = {"UIDVALIDITY": [b"2"], "UIDNEXT": [b"3"], "HIGHESTMODSEQ": [b"10"]}
    gmail.LabelSync(ACCOUNT, NM(), "pw").run()  # type: ignore[arg-type]
    assert ("FETCH", "1:2", "(UID X-GM-LABELS BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])") in conn.calls


def test_duplicate_message_ids_are_not_moved(conn: FakeConn) -> None:
    conn.folders[ALL]["dup@x"] = [b"10", b"11"]
    client = imap.WriteClient(ACCOUNT.imap, "pw", ALL)
    assert client.move([ALL], "dup@x", "[Gmail]/Trash") == imap.Outcome.AMBIGUOUS
    assert not [c for c in conn.calls if c[0] in ("COPY", "MOVE")]


def test_labels_wait_for_messages_not_downloaded_yet(conn: FakeConn, tmp_path: Path) -> None:
    class NM:
        mail_dir = tmp_path

        def __init__(self) -> None:
            self.batches: list = []

        def tag_batch(self, ops):
            self.batches.append(ops)

        def search_messages(self, query, offset, limit, include_excluded=True):
            return ["m1@x"] if '"m1@x"' in query else []

    conn.responses = {"UIDVALIDITY": [b"7"], "UIDNEXT": [b"4"], "HIGHESTMODSEQ": [b"5"]}
    conn.fetch_data = [
        (
            b"1 (UID 1 X-GM-LABELS (Work) BODY[HEADER.FIELDS (MESSAGE-ID)] {20}",
            b"Message-ID: <m1@x>\r\n\r\n",
        ),
        b")",
        (
            b"2 (UID 2 X-GM-LABELS (Travel) BODY[HEADER.FIELDS (MESSAGE-ID)] {20}",
            b"Message-ID: <m2@x>\r\n\r\n",
        ),
        b")",
        # A reply whose label item cannot be read must not strip labels.
        (b"3 (UID 3 BODY[HEADER.FIELDS (MESSAGE-ID)] {20}", b"Message-ID: <m1@x>\r\n\r\n"),
        b")",
    ]
    nm = NM()
    gmail.LabelSync(ACCOUNT, nm, "pw").run()  # type: ignore[arg-type]
    state = (tmp_path / gmail.STATE_FILE).read_text()
    assert '"last_uid": 1' in state  # m2 (UID 2) is not local yet: read it again next time
    [(add, _remove, query)] = nm.batches[0]
    assert (add, query) == (["Work"], 'id:"m1@x"')
