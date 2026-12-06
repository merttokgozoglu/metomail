"""Moves happen on the server first; nothing a refusing server does may cost mail.

From the second review: a move pushed as "upload copy, expunge original" lost
the message when the server refused the upload, and a folder the server would
not create stopped every later sync. Undo of a still-queued archive and
fallback folders had their own gaps.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from tests.conftest import sync
from tests.integration import seed
from tests.integration.conftest import imap, threads

pytestmark = pytest.mark.integration


def _raw(mid: str, subject: str) -> bytes:
    return (
        f"From: x@x.test\r\nTo: me@x.test\r\nSubject: {subject}\r\nMessage-ID: <{mid}>\r\n"
        f"Date: Mon, 1 Jan 2024 10:00:00 +0000\r\n\r\n{subject}\r\n"
    ).encode()


def _act(client: TestClient, aid: str, action: str, tid: str, source: str | None = None) -> dict:
    r = client.post(
        f"/api/accounts/{aid}/actions",
        json={"action": action, "thread_ids": [tid], "source": source},
    )
    assert r.status_code == 200, r.text
    return r.json()


def test_a_refused_destination_keeps_the_original_and_sync_going(
    app_client: TestClient, account: dict
) -> None:
    aid, me = account["id"], account["email"]
    ctx = app_client.app.state.ctx  # type: ignore[attr-defined]
    svc = ctx.service(aid)
    svc.account.roles["archive"] = "Bad\x7fName"  # a name Dovecot will not create
    tid = threads(app_client, aid, "in:inbox")["threads"][0]["thread_id"]
    _act(app_client, aid, "archive", tid, "inbox")
    for _ in range(3):
        sync(app_client, aid)
    conn = imap(me)
    assert seed.folder_count(conn, "INBOX") == seed.FOLDERS["INBOX"], "original lost"
    conn.append("INBOX", None, None, _raw("later@x.test", "Arrived later"))
    conn.logout()
    sync(app_client, aid)
    assert threads(app_client, aid, 'subject:"Arrived later"')["total"] == 1, "sync stuck"


def test_search_view_actions_take_the_inbox_copy_not_the_real_one(
    app_client: TestClient, account: dict
) -> None:
    aid, me = account["id"], account["email"]
    conn = imap(me)
    conn.append("Archive", None, None, _raw("victim@bank.test", "Real statement"))
    conn.append("INBOX", None, None, _raw("victim@bank.test", "Forged"))
    conn.logout()
    sync(app_client, aid)
    tid = threads(app_client, aid, "id:victim@bank.test")["threads"][0]["thread_id"]
    _act(app_client, aid, "trash", tid)  # no source: a search result
    sync(app_client, aid)
    _act(app_client, aid, "delete_forever", tid, "trash")
    sync(app_client, aid)
    conn = imap(me)
    assert len(seed.search(conn, "Archive", 'SUBJECT "Real statement"')) == 1
    conn.logout()


def test_ambiguous_copies_are_left_alone_and_reported(
    app_client: TestClient, account: dict
) -> None:
    aid, me = account["id"], account["email"]
    conn = imap(me)
    conn.append("Archive", None, None, _raw("twice@x.test", "In two folders"))
    conn.append('"Cloud Providers"', None, None, _raw("twice@x.test", "In two folders"))
    conn.logout()
    sync(app_client, aid)
    tid = threads(app_client, aid, "id:twice@x.test")["threads"][0]["thread_id"]
    out = _act(app_client, aid, "trash", tid)
    assert out["messages"] == 0 and out["skipped"] == 1
    out = _act(app_client, aid, "trash", tid, "folder:Cloud Providers")
    assert out["messages"] == 1


def test_undo_of_a_still_queued_archive(app_client: TestClient, account: dict) -> None:
    aid, me = account["id"], account["email"]
    tid = threads(app_client, aid, "in:inbox")["threads"][0]["thread_id"]
    _act(app_client, aid, "archive", tid, "inbox")
    _act(app_client, aid, "inbox", tid, "archive")  # before any sync ran
    sync(app_client, aid)
    conn = imap(me)
    assert seed.folder_count(conn, "INBOX") == seed.FOLDERS["INBOX"]
    assert seed.folder_count(conn, "Archive") == seed.FOLDERS["Archive"]
    conn.logout()
    assert threads(app_client, aid, "in:inbox")["total"] == seed.FOLDERS["INBOX"]


def test_a_created_fallback_folder_becomes_the_role(app_client: TestClient, account: dict) -> None:
    aid, me = account["id"], account["email"]
    ctx = app_client.app.state.ctx  # type: ignore[attr-defined]
    svc = ctx.service(aid)
    svc.account.roles.pop("archive")
    tid = threads(app_client, aid, "in:inbox")["threads"][0]["thread_id"]
    _act(app_client, aid, "archive", tid, "inbox")
    sync(app_client, aid)
    assert ctx.accounts.get(aid).roles["archive"] == "Archive"
    _act(app_client, aid, "inbox", tid, "archive")
    sync(app_client, aid)
    conn = imap(me)
    assert seed.folder_count(conn, "INBOX") == seed.FOLDERS["INBOX"]
    conn.logout()
