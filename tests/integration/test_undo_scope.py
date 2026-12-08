"""Undo touches only what the action moved (fresh review, 2026-12-08).

Letting the server decide where a message is (for an Undo pressed before the
next sync) applied to every message of a conversation, not only to the ids
Undo names. Messages that were never in the view were counted, tagged and
reported as moved, and Undo then moved their older copies: out of Trash into
the Inbox, or a received message into Sent. Accounts without an Archive
folder could not undo before the fallback folder was recorded.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from tests.conftest import sync
from tests.integration import seed
from tests.integration.conftest import imap, threads

pytestmark = pytest.mark.integration


def _raw(mid: str, subject: str, sender: str, to: str, reply_to: str | None = None) -> bytes:
    thread = f"In-Reply-To: <{reply_to}>\r\nReferences: <{reply_to}>\r\n" if reply_to else ""
    return (
        f"From: {sender}\r\nTo: {to}\r\nSubject: {subject}\r\nMessage-ID: <{mid}>\r\n{thread}"
        f"Date: Mon, 1 Jan 2024 10:00:00 +0000\r\n\r\n{subject}\r\n"
    ).encode()


def _add(me: str, folder: str, raw: bytes) -> None:
    conn = imap(me)
    conn.append(f'"{folder}"', None, None, raw)
    conn.logout()


def _act(client: TestClient, aid: str, body: dict) -> dict:
    r = client.post(f"/api/accounts/{aid}/actions", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def _undo(client: TestClient, aid: str, action: str, folder: str | None, outcome: dict) -> None:
    """What the web UI sends for Undo (undoFromOrigins in App.tsx)."""
    now = f"folder:{folder}" if action == "move" else {"trash": "trash", "spam": "spam"}[action]
    for o in outcome["origins"]:
        body = {"message_ids": o["message_ids"], "source": now}
        if o["role"] == "inbox":
            body["action"] = "inbox"
        else:
            body.update(action="move", folder=o["folder"])
        _act(client, aid, body)


def _counts(me: str) -> dict[str, int]:
    conn = imap(me)
    try:
        return {f: seed.folder_count(conn, f) for f in seed.FOLDERS}
    finally:
        conn.logout()


def test_undo_of_a_thread_trash_leaves_older_trash_alone(
    app_client: TestClient, account: dict
) -> None:
    aid, me = account["id"], account["email"]
    _add(me, "Trash", _raw("orig@r4.test", "Topic", "bob@x.test", me))  # trashed last week
    _add(me, "INBOX", _raw("reply@r4.test", "Re: Topic", "bob@x.test", me, "orig@r4.test"))
    sync(app_client, aid)
    tid = threads(app_client, aid, "id:reply@r4.test")["threads"][0]["thread_id"]
    out = _act(app_client, aid, {"action": "trash", "thread_ids": [tid], "source": "inbox"})
    reported = [m for o in out["origins"] for m in o["message_ids"]]
    _undo(app_client, aid, "trash", None, out)
    sync(app_client, aid)
    counts = _counts(me)
    assert (counts["INBOX"], counts["Trash"]) == (
        seed.FOLDERS["INBOX"] + 1,
        seed.FOLDERS["Trash"] + 1,
    ), f"undo pulled the older message out of Trash; origins reported {reported}"


def test_undo_of_a_thread_move_leaves_older_filed_mail_alone(
    app_client: TestClient, account: dict
) -> None:
    aid, me = account["id"], account["email"]
    folder = "Cloud Providers"
    _add(me, folder, _raw("orig2@r4.test", "Invoice", "bob@x.test", me))  # filed long ago
    _add(me, "INBOX", _raw("reply2@r4.test", "Re: Invoice", "bob@x.test", me, "orig2@r4.test"))
    sync(app_client, aid)
    tid = threads(app_client, aid, "id:reply2@r4.test")["threads"][0]["thread_id"]
    out = _act(
        app_client,
        aid,
        {"action": "move", "folder": folder, "thread_ids": [tid], "source": "inbox"},
    )
    _undo(app_client, aid, "move", folder, out)
    sync(app_client, aid)
    counts = _counts(me)
    assert (counts["INBOX"], counts[folder]) == (
        seed.FOLDERS["INBOX"] + 1,
        seed.FOLDERS[folder] + 1,
    ), f"undo pulled the filed message into the Inbox; outcome {out}"


def test_undo_of_a_trash_in_sent_does_not_file_received_mail_in_sent(
    app_client: TestClient, account: dict
) -> None:
    aid, me = account["id"], account["email"]
    _add(me, "Trash", _raw("bob3@r4.test", "Lunch?", "bob@x.test", me))  # trashed earlier
    _add(me, "Sent", _raw("mine3@r4.test", "Re: Lunch?", me, "bob@x.test", "bob3@r4.test"))
    sync(app_client, aid)
    tid = threads(app_client, aid, "id:mine3@r4.test")["threads"][0]["thread_id"]
    out = _act(app_client, aid, {"action": "trash", "thread_ids": [tid], "source": "sent"})
    _undo(app_client, aid, "trash", None, out)
    sync(app_client, aid)
    conn = imap(me)
    try:
        in_sent = seed.search(conn, "Sent", 'FROM "bob@x.test"')
    finally:
        conn.logout()
    assert not in_sent, f"Bob's message was filed into Sent by Undo; outcome {out}"


def test_thread_trash_counts_only_what_it_moves(app_client: TestClient, account: dict) -> None:
    aid, me = account["id"], account["email"]
    _add(me, "Sent", _raw("mine4@r4.test", "Plan", me, "bob@x.test"))
    _add(me, "INBOX", _raw("bob4@r4.test", "Re: Plan", "bob@x.test", me, "mine4@r4.test"))
    sync(app_client, aid)
    tid = threads(app_client, aid, "id:bob4@r4.test")["threads"][0]["thread_id"]
    out = _act(app_client, aid, {"action": "trash", "thread_ids": [tid], "source": "inbox"})
    assert out["messages"] == 1, out


def test_thread_trash_from_inbox_leaves_the_sent_reply_in_sent_view(
    app_client: TestClient, account: dict
) -> None:
    aid, me = account["id"], account["email"]
    _add(me, "Sent", _raw("mine5@r4.test", "Plan", me, "bob@x.test"))
    _add(me, "INBOX", _raw("bob5@r4.test", "Re: Plan", "bob@x.test", me, "mine5@r4.test"))
    sync(app_client, aid)
    tid = threads(app_client, aid, "id:bob5@r4.test")["threads"][0]["thread_id"]
    _act(app_client, aid, {"action": "trash", "thread_ids": [tid], "source": "inbox"})
    # Before the next sync: the Sent reply was tagged deleted although it never moved.
    assert threads(app_client, aid, "id:mine5@r4.test and in:sent")["total"] == 1


def test_undo_right_after_archive_without_an_archive_role(
    app_client: TestClient, account: dict
) -> None:
    """A server with no Archive folder: metomail files into a fallback it creates
    on first use, and records the role only when the move is applied."""
    aid, me = account["id"], account["email"]
    ctx = app_client.app.state.ctx  # type: ignore[attr-defined]
    svc = ctx.service(aid)
    del svc.account.roles["archive"]
    svc.accounts.save(svc.account)
    tid = threads(app_client, aid, "in:inbox")["threads"][0]["thread_id"]
    out = _act(app_client, aid, {"action": "archive", "thread_ids": [tid], "source": "inbox"})
    assert out["messages"] == 1
    for o in out["origins"]:  # undoFromOrigins: role inbox -> action inbox, source "archive"
        _act(
            app_client,
            aid,
            {"action": "inbox", "message_ids": o["message_ids"], "source": "archive"},
        )
    sync(app_client, aid)
    counts = _counts(me)
    assert counts["INBOX"] == seed.FOLDERS["INBOX"], f"Undo did nothing: {counts}"
