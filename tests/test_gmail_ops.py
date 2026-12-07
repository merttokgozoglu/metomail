"""Gmail operations against a scripted stand-in for imaplib.

There is no Gmail in CI, so these pin down what metomail *sends*: the IMAP
commands, their arguments and how replies are read. They cannot prove how
Gmail reacts; see the UNVERIFIED notes in metomail/imap.py.
"""

from __future__ import annotations

import imaplib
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
        if command == "SEARCH" and "X-GM-LABELS" in args:
            low, high = (int(x) for x in args[1].split(":"))
            found = [u for u in self.inbox_uids if low <= u <= high]
            return self.inbox_search_typ, [b" ".join(str(u).encode() for u in found)]
        if command == "SEARCH":
            mid = args[1].split("rfc822msgid:")[1].rstrip('"')
            uids = self.folders.get(self.selected or "", {}).get(mid, [])
            return "OK", [b" ".join(uids)]
        if command == "FETCH":
            if "X-GM-LABELS" not in args[1]:
                return self.id_fetch_typ, self.id_fetch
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
    def __init__(
        self,
        mail_dir: Path,
        local: set[str],
        inbox: set[str] = frozenset(),
        mirrored: set[str] = frozenset(),
    ):
        self.mail_dir = mail_dir
        self.local = set(local)
        self.inbox = set(inbox)
        self.mirrored = set(mirrored)  # files in the local INBOX folder
        self.batches: list = []

    def tag_batch(self, ops):
        self.batches.append(ops)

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
            "(UID X-GM-LABELS BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)]) (CHANGEDSINCE 100)",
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
    assert "inbox_checked" not in json.loads((tmp_path / gmail.STATE_FILE).read_text())


def test_inbox_zero_is_a_valid_answer(conn: FakeConn, tmp_path: Path) -> None:
    _pulled(tmp_path, 3)
    conn.responses = {"UIDVALIDITY": [b"7"], "UIDNEXT": [b"4"], "HIGHESTMODSEQ": [b"5"]}
    (tmp_path / gmail.STATE_FILE).write_text('{"uidvalidity": 7, "last_uid": 3, "modseq": 5}')
    synthetic = "notmuch-sha1-2fc2f717297369efd7f05398e6c39b8f4a5f17c7"
    nm = FakeNM(tmp_path, {"m1@x", synthetic}, inbox={"m1@x", synthetic})
    gmail.LabelSync(ACCOUNT, nm, "pw").run()  # type: ignore[arg-type]
    # A message without a Message-ID cannot be matched, so it is left alone.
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
    (tmp_path / gmail.STATE_FILE).write_text('{"uidvalidity": 7, "inbox_checked": 9e99}')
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


def test_cursor_waits_a_day_at_most(conn: FakeConn, tmp_path: Path) -> None:
    _pulled(tmp_path, 3)
    conn.responses = {"UIDVALIDITY": [b"7"], "UIDNEXT": [b"4"], "HIGHESTMODSEQ": [b"5"]}
    conn.fetch_data = _labels(1, "m1@x", "Work") + _labels(2, "gone@x", "Work")
    (tmp_path / gmail.STATE_FILE).write_text('{"uidvalidity": 7, "inbox_checked": 9e99}')
    nm = FakeNM(tmp_path, {"m1@x"})
    gmail.LabelSync(ACCOUNT, nm, "pw").run()  # type: ignore[arg-type]
    state = json.loads((tmp_path / gmail.STATE_FILE).read_text())
    assert state["last_uid"] == 1 and state["held"]["uid"] == 2
    state["held"]["since"] -= gmail.INBOX_CHECK_EVERY + 1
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
    state = '{"uidvalidity": 7, "last_uid": 0, "modseq": 5, "inbox_checked": 9e99}'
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


def test_label_fetch_with_changedsince_works_with_this_pythons_imaplib() -> None:
    """Python 3.15's imaplib takes exactly two arguments for UID FETCH; the
    CHANGEDSINCE modifier as a third crashed every label pass (live,
    2026-12-07, image on Python 3.15)."""
    sent: list[str] = []
    gmail.LabelSync._fetch(None, _real_imaplib(sent), "1:5", 7, {})  # type: ignore[arg-type]
    assert sent == [
        "UID FETCH 1:5 (UID X-GM-LABELS BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)]) (CHANGEDSINCE 7)"
    ]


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
