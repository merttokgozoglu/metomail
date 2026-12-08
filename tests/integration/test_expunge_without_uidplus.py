"""Moves and deletions on a server without MOVE or UIDPLUS.

There a move is COPY, a \\Deleted flag and a plain EXPUNGE, and a plain EXPUNGE
removes every message flagged \\Deleted in the folder: also the ones another
mail client flagged and left for the user to recover (robustness audit). A
retry copies again rather than guess that an earlier copy is the message.

Dovecot has both extensions; the client is told it has neither.
"""

from __future__ import annotations

import imaplib
import uuid

import pytest

from metomail import imap as imap_module
from metomail.accounts import Server
from metomail.imap import ImapError, Outcome, WriteClient
from tests.integration import seed
from tests.integration.conftest import HOST, PASSWORD, PORT, imap

pytestmark = pytest.mark.integration


def _raw(mid: str, subject: str) -> bytes:
    return (
        f"From: a@x.test\r\nTo: b@x.test\r\nSubject: {subject}\r\n"
        f"Message-ID: <{mid}>\r\nDate: Mon, 1 Jan 2024 10:00:00 +0000\r\n\r\n{subject}\r\n"
    ).encode()


@pytest.fixture
def mailbox() -> str:
    user = f"t{uuid.uuid4().hex[:10]}@metomail.test"
    conn = seed.connect(HOST, int(PORT or 143), user, PASSWORD)
    for folder in ("Archive", "Trash"):
        conn.create(f'"{folder}"')
    # Flagged for deletion by another client and not expunged yet.
    assert conn.append("INBOX", "(\\Deleted)", None, _raw("kept@x.test", "Kept"))[0] == "OK"
    assert conn.append("INBOX", None, None, _raw("mine@x.test", "Mine"))[0] == "OK"
    conn.logout()
    return user


def _client(user: str) -> WriteClient:
    client = WriteClient(Server(HOST, int(PORT or 143), "none", user), PASSWORD)
    client.caps -= {"MOVE", "UIDPLUS"}
    return client


def _ids(user: str, folder: str, mid: str) -> list[bytes]:
    conn = imap(user)
    try:
        return seed.search(conn, folder, f'HEADER Message-ID "<{mid}>"')
    finally:
        conn.logout()


def _still_flagged(user: str, mid: str) -> bool:
    conn = imap(user)
    try:
        conn.select('"INBOX"', readonly=True)
        typ, data = conn.search(None, "DELETED", f'HEADER Message-ID "<{mid}>"')
        return typ == "OK" and bool(data[0].split())
    finally:
        conn.logout()


def test_a_move_leaves_other_deleted_messages_alone(mailbox: str) -> None:
    with _client(mailbox) as client:
        assert client.move(["INBOX"], "mine@x.test", "Archive") == Outcome.DONE
    assert len(_ids(mailbox, "Archive", "mine@x.test")) == 1
    assert _ids(mailbox, "INBOX", "mine@x.test") == []
    assert len(_ids(mailbox, "INBOX", "kept@x.test")) == 1, "another client's message expunged"
    assert _still_flagged(mailbox, "kept@x.test"), "its \\Deleted flag was not put back"


def test_a_delete_leaves_other_deleted_messages_alone(mailbox: str) -> None:
    with _client(mailbox) as client:
        assert client.delete(["INBOX"], "mine@x.test") == Outcome.DONE
    assert _ids(mailbox, "INBOX", "mine@x.test") == []
    assert len(_ids(mailbox, "INBOX", "kept@x.test")) == 1
    assert _still_flagged(mailbox, "kept@x.test")


def test_a_retry_after_a_refused_expunge_loses_nothing(mailbox: str) -> None:
    with _client(mailbox) as client:
        real = client.conn.expunge
        client.conn.expunge = lambda: ("NO", [b"Try again later"])  # type: ignore[method-assign]
        with pytest.raises(ImapError):
            client.move(["INBOX"], "mine@x.test", "Archive")
        assert _still_flagged(mailbox, "kept@x.test"), "flag lost when the expunge failed"
        client.conn.expunge = real  # type: ignore[method-assign]
        assert client.move(["INBOX"], "mine@x.test", "Archive") == Outcome.DONE
    # Copied again on the retry: a duplicate, never a loss.
    assert len(_ids(mailbox, "Archive", "mine@x.test")) == 2
    assert _ids(mailbox, "INBOX", "mine@x.test") == []
    assert len(_ids(mailbox, "INBOX", "kept@x.test")) == 1


@pytest.mark.parametrize("refusal", ["NO", "BAD"])
def test_flags_lifted_before_a_refusal_are_put_back(
    mailbox: str, monkeypatch: pytest.MonkeyPatch, refusal: str
) -> None:
    conn = imap(mailbox)
    assert conn.append("INBOX", "(\\Deleted)", None, _raw("kept2@x.test", "Kept 2"))[0] == "OK"
    conn.logout()
    monkeypatch.setattr(imap_module, "_chunks", lambda uids: iter(uids))  # one UID per STORE
    with _client(mailbox) as client:
        real = client.conn.uid
        lifts = 0

        def uid(command: str, *args: str):  # the second lift is refused
            nonlocal lifts
            if command == "STORE" and args[1] == "-FLAGS.SILENT":
                lifts += 1
                if lifts == 2:
                    if refusal == "BAD":  # imaplib raises for BAD
                        raise imaplib.IMAP4.error("STORE command error: BAD")
                    return "NO", [b"Not now"]
            return real(command, *args)

        client.conn.uid = uid  # type: ignore[method-assign]
        with pytest.raises((ImapError, imaplib.IMAP4.error)):
            client.delete(["INBOX"], "mine@x.test")
    assert _still_flagged(mailbox, "kept@x.test") and _still_flagged(mailbox, "kept2@x.test")
    assert len(_ids(mailbox, "INBOX", "kept@x.test")) == 1
    assert len(_ids(mailbox, "INBOX", "kept2@x.test")) == 1


def test_a_message_flagged_elsewhere_is_still_moved(mailbox: str) -> None:
    # Moving the message another client flagged: the copy must still be made,
    # even though its \\Deleted flag looks like a half-finished earlier move.
    with _client(mailbox) as client:
        assert client.move(["INBOX"], "kept@x.test", "Archive") == Outcome.DONE
    assert len(_ids(mailbox, "Archive", "kept@x.test")) == 1
    assert _ids(mailbox, "INBOX", "kept@x.test") == []
    assert len(_ids(mailbox, "INBOX", "mine@x.test")) == 1


def test_another_message_with_the_same_id_is_not_taken_for_a_copy(mailbox: str) -> None:
    # A message another client flagged, and a different message (a sender can
    # reuse any Message-ID) already in Archive: the move must still copy.
    conn = imap(mailbox)
    other = _raw("kept@x.test", "Not the same message at all")
    assert conn.append('"Archive"', None, None, other)[0] == "OK"
    conn.logout()
    with _client(mailbox) as client:
        assert client.move(["INBOX"], "kept@x.test", "Archive") == Outcome.DONE
    assert len(_ids(mailbox, "Archive", "kept@x.test")) == 2, "the original was not copied"
    assert _ids(mailbox, "INBOX", "kept@x.test") == []
