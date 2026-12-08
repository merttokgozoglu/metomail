"""Undo puts each message back where it was taken from, whenever it is pressed.

Undo of a trash in a folder view moves the message back from Trash. Pressed
before the next sync, the message file was not in Trash yet, the move found
nothing to take and Undo did nothing (measured: ``messages: 0``, the message
stayed in Trash). Searches restored everything to the Inbox, because where
each message came from was not known; the server now reports it.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from metomail.actions import run_pending
from tests.conftest import sync
from tests.integration import seed
from tests.integration.conftest import imap, threads

pytestmark = pytest.mark.integration


def _act(client: TestClient, aid: str, body: dict) -> dict:
    r = client.post(f"/api/accounts/{aid}/actions", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def _undo(client: TestClient, aid: str, action: str, outcome: dict) -> None:
    """What the web UI sends for Undo (undoFromOrigins in App.tsx)."""
    now = {"archive": "archive", "trash": "trash", "spam": "spam"}[action]
    assert outcome["origins"], "the server reported no origins"
    for o in outcome["origins"]:
        body = {"message_ids": o["message_ids"], "source": now}
        if o["role"] == "inbox":
            body["action"] = "inbox"
        else:
            body.update(action="move", folder=o["folder"])
        assert _act(client, aid, body)["messages"] == len(o["message_ids"])


def _server_counts(me: str) -> dict[str, int]:
    conn = imap(me)
    try:
        return {f: seed.folder_count(conn, f) for f in seed.FOLDERS}
    finally:
        conn.logout()


def test_undo_of_a_trash_before_any_sync(app_client: TestClient, account: dict) -> None:
    aid, me = account["id"], account["email"]
    tid = threads(app_client, aid, 'folder:"Cloud Providers"')["threads"][0]["thread_id"]
    out = _act(
        app_client,
        aid,
        {"action": "trash", "thread_ids": [tid], "source": "folder:Cloud Providers"},
    )
    assert out["origins"] == [
        {"folder": "Cloud Providers", "role": None, "message_ids": out["origins"][0]["message_ids"]}
    ]
    _undo(app_client, aid, "trash", out)
    sync(app_client, aid)
    assert _server_counts(me) == seed.FOLDERS
    assert threads(app_client, aid, 'folder:"Cloud Providers"')["total"] == 3


def test_undo_after_the_server_moved_it_but_before_mbsync(
    app_client: TestClient, account: dict
) -> None:
    aid, me = account["id"], account["email"]
    ctx = app_client.app.state.ctx  # type: ignore[attr-defined]
    tid = threads(app_client, aid, "folder:Archive")["threads"][0]["thread_id"]
    out = _act(app_client, aid, {"action": "trash", "thread_ids": [tid], "source": "archive"})
    assert run_pending(ctx.service(aid)) == (1, 0)  # on the server; local file still in Archive
    _undo(app_client, aid, "trash", out)
    sync(app_client, aid)
    assert _server_counts(me) == seed.FOLDERS


def test_undo_of_a_search_returns_each_message_to_its_own_folder(
    app_client: TestClient, account: dict
) -> None:
    aid, me = account["id"], account["email"]
    picked = [
        threads(app_client, aid, q)["threads"][0]["thread_id"]
        for q in ("in:inbox", "folder:Archive", 'folder:"Cloud Providers"')
    ]
    out = _act(app_client, aid, {"action": "trash", "thread_ids": picked, "source": None})
    assert out["messages"] == 3
    assert {o["folder"] for o in out["origins"]} == {"INBOX", "Archive", "Cloud Providers"}
    sync(app_client, aid)
    moved = _server_counts(me)
    assert moved["Trash"] == seed.FOLDERS["Trash"] + 3
    _undo(app_client, aid, "trash", out)
    sync(app_client, aid)
    assert _server_counts(me) == seed.FOLDERS
    assert threads(app_client, aid, "in:inbox")["total"] == seed.FOLDERS["INBOX"]
