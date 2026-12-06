"""One Message-ID, several files: actions must touch only the copy you acted on.

notmuch merges files that share a Message-ID into one message. A sender can
reuse the Message-ID of a message you already have, and mail you send to
yourself legitimately sits in both INBOX and Sent. An action taken on the
inbox copy must not move or delete the others.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from tests.conftest import sync
from tests.integration import seed
from tests.integration.conftest import imap, threads

pytestmark = pytest.mark.integration


def _raw(mid: str, subject: str, sender: str, to: str) -> bytes:
    return (
        f"From: {sender}\r\nTo: {to}\r\nSubject: {subject}\r\nMessage-ID: <{mid}>\r\n"
        f"Date: Mon, 1 Jan 2024 10:00:00 +0000\r\n\r\n{subject}\r\n"
    ).encode()


def _add(account: dict, folder: str, raw: bytes) -> None:
    conn = imap(account["email"])
    conn.append(f'"{folder}"', None, None, raw)
    conn.logout()


def test_spoofed_message_id_cannot_drag_the_real_message_along(
    app_client: TestClient, account: dict
) -> None:
    aid = account["id"]
    _add(
        account,
        "Archive",
        _raw("victim@bank.test", "Real statement", "bank@bank.test", account["email"]),
    )
    _add(
        account,
        "INBOX",
        _raw("victim@bank.test", "WIN A PRIZE", "spam@evil.test", account["email"]),
    )
    sync(app_client, aid)
    tid = threads(app_client, aid, "id:victim@bank.test")["threads"][0]["thread_id"]
    for action in ("spam", "delete_forever"):
        app_client.post(
            f"/api/accounts/{aid}/actions",
            json={"action": action, "thread_ids": [tid], "source": "inbox"},
        )
        sync(app_client, aid)
    conn = imap(account["email"])
    assert seed.folder_count(conn, "Archive") == seed.FOLDERS["Archive"] + 1, "real copy moved"
    assert len(seed.search(conn, "Archive", 'SUBJECT "Real statement"')) == 1
    assert seed.folder_count(conn, "Junk") == seed.FOLDERS["Junk"] + 1
    conn.logout()


def test_trash_and_undo_leave_sent_and_user_folders_alone(
    app_client: TestClient, account: dict
) -> None:
    aid, me = account["id"], account["email"]
    raw = _raw("self@me.test", "Note to self", me, me)
    _add(account, "INBOX", raw)
    _add(account, "Sent", raw)
    _add(account, "Cloud Providers", _raw("older@x.test", "Older in a folder", "x@x.test", me))
    sync(app_client, aid)
    tid = threads(app_client, aid, "id:self@me.test")["threads"][0]["thread_id"]
    app_client.post(
        f"/api/accounts/{aid}/actions",
        json={"action": "trash", "thread_ids": [tid], "source": "inbox"},
    )
    sync(app_client, aid)
    conn = imap(me)
    assert seed.folder_count(conn, "Sent") == seed.FOLDERS["Sent"] + 1
    conn.logout()
    # Undo puts back what the trash took, and only that.
    app_client.post(
        f"/api/accounts/{aid}/actions",
        json={"action": "inbox", "thread_ids": [tid], "source": "trash"},
    )
    sync(app_client, aid)
    conn = imap(me)
    assert seed.folder_count(conn, "Sent") == seed.FOLDERS["Sent"] + 1
    assert seed.folder_count(conn, "Trash") == seed.FOLDERS["Trash"]
    assert seed.folder_count(conn, "INBOX") == seed.FOLDERS["INBOX"] + 1
    assert seed.folder_count(conn, "Cloud Providers") == seed.FOLDERS["Cloud Providers"] + 1
    conn.logout()


def test_moving_to_inbox_without_a_source_does_not_raid_user_folders(
    app_client: TestClient, account: dict
) -> None:
    aid, me = account["id"], account["email"]
    tid = threads(app_client, aid, 'folder:"Cloud Providers"')["threads"][0]["thread_id"]
    app_client.post(f"/api/accounts/{aid}/actions", json={"action": "inbox", "thread_ids": [tid]})
    sync(app_client, aid)
    conn = imap(me)
    assert seed.folder_count(conn, "Cloud Providers") == seed.FOLDERS["Cloud Providers"]
    conn.logout()
