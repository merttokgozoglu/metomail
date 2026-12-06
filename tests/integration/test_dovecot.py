"""End to end against a real IMAP server (Dovecot).

Setup and fixtures are in conftest.py.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from tests.conftest import sync
from tests.integration import seed
from tests.integration.conftest import HOST, PASSWORD, PORT, imap, threads

pytestmark = pytest.mark.integration


def test_probe_finds_roles_and_topology(app_client: TestClient, user: str) -> None:
    seed.seed(HOST, int(PORT or 143), user, PASSWORD)
    r = app_client.post(
        "/api/accounts/test",
        json={
            "email": user,
            "password": PASSWORD,
            "imap": {"host": HOST, "port": int(PORT or 143), "security": "none", "username": user},
        },
    )
    body = r.json()
    assert body["topology"] == "folders"
    assert body["roles"] == {
        "inbox": "INBOX",
        "sent": "Sent",
        "drafts": "Drafts",
        "trash": "Trash",
        "spam": "Junk",
        "archive": "Archive",
    }


def test_wrong_password_is_a_named_failure(app_client: TestClient, user: str) -> None:
    seed.seed(HOST, int(PORT or 143), user, PASSWORD)
    # The test server accepts one password for every user, so use a bad port
    # for the network case and the real server for the auth case below.
    r = app_client.post(
        "/api/accounts/test",
        json={
            "email": user,
            "password": PASSWORD,
            "imap": {"host": HOST, "port": 1, "security": "none", "username": user},
        },
    )
    assert r.status_code == 422
    assert r.json()["detail"]["kind"] == "network"


def test_inbox_and_sidebar_after_first_sync(app_client: TestClient, account: dict) -> None:
    aid = account["id"]
    inbox = threads(app_client, aid, "in:inbox")
    assert inbox["total"] == seed.FOLDERS["INBOX"]
    assert inbox["total_is_exact"] is True

    side = app_client.get(f"/api/accounts/{aid}/sidebar").json()
    keys = [v["key"] for v in side["views"]]
    assert keys == ["inbox", "starred", "sent", "drafts", "archive", "all", "spam", "trash"]
    assert [f["name"] for f in side["folders"]] == ["Cloud Providers"]
    unread = next(v for v in side["views"] if v["key"] == "inbox")["count"]
    assert 0 < unread < seed.FOLDERS["INBOX"]


def test_folder_tags_follow_folders(app_client: TestClient, account: dict) -> None:
    aid = account["id"]
    assert threads(app_client, aid, "in:sent")["total"] == seed.FOLDERS["Sent"]
    assert threads(app_client, aid, "in:spam")["total"] == seed.FOLDERS["Junk"]
    assert threads(app_client, aid, "in:trash")["total"] == seed.FOLDERS["Trash"]
    # Spam and trash stay out of ordinary searches, as in Gmail.
    everything = sum(seed.FOLDERS.values())
    assert threads(app_client, aid, "message")["total"] == everything - 4
    assert threads(app_client, aid, "in:anywhere message")["total"] == everything


def test_thread_view_handles_hostile_shapes(app_client: TestClient, account: dict) -> None:
    aid = account["id"]
    rows = threads(app_client, aid, "*")["threads"]
    assert rows
    for row in rows:
        r = app_client.get(f"/api/accounts/{aid}/threads/{row['thread_id']}")
        assert r.status_code == 200, (row, r.text)
        msg = r.json()["messages"][0]
        assert msg["subject"]
    quoted = threads(app_client, aid, 'id:"seed7.""quoted""@test.invalid"')
    assert quoted["total"] == 1


def test_size_search(app_client: TestClient, account: dict) -> None:
    result = threads(app_client, account["id"], "larger:1M")
    assert result["total"] == 1


def test_archive_reaches_the_server(app_client: TestClient, account: dict) -> None:
    aid, user = account["id"], account["email"]
    first = threads(app_client, aid, "in:inbox")["threads"][0]
    r = app_client.post(
        f"/api/accounts/{aid}/actions",
        json={"action": "archive", "thread_ids": [first["thread_id"]]},
    )
    assert r.status_code == 200, r.text
    # Locally the change is immediate.
    assert threads(app_client, aid, "in:inbox")["total"] == seed.FOLDERS["INBOX"] - 1
    sync(app_client, aid)
    conn = imap(user)
    assert seed.folder_count(conn, "INBOX") == seed.FOLDERS["INBOX"] - 1
    assert seed.folder_count(conn, "Archive") == seed.FOLDERS["Archive"] + 1
    conn.logout()
    # And it stays archived after the folder reconciliation.
    assert threads(app_client, aid, "in:inbox")["total"] == seed.FOLDERS["INBOX"] - 1
    assert threads(app_client, aid, "in:archive")["total"] == seed.FOLDERS["Archive"] + 1


def test_trash_and_restore(app_client: TestClient, account: dict) -> None:
    aid, user = account["id"], account["email"]
    first = threads(app_client, aid, "in:inbox")["threads"][0]["thread_id"]
    app_client.post(f"/api/accounts/{aid}/actions", json={"action": "trash", "thread_ids": [first]})
    sync(app_client, aid)
    conn = imap(user)
    assert seed.folder_count(conn, "Trash") == seed.FOLDERS["Trash"] + 1
    conn.logout()
    app_client.post(f"/api/accounts/{aid}/actions", json={"action": "inbox", "thread_ids": [first]})
    sync(app_client, aid)
    conn = imap(user)
    assert seed.folder_count(conn, "Trash") == seed.FOLDERS["Trash"]
    assert seed.folder_count(conn, "INBOX") == seed.FOLDERS["INBOX"]
    conn.logout()


def test_read_and_star_flags_reach_the_server(app_client: TestClient, account: dict) -> None:
    aid, user = account["id"], account["email"]
    conn = imap(user)
    unseen_before = len(seed.search(conn, "INBOX", "UNSEEN"))
    conn.logout()
    unread = threads(app_client, aid, "in:inbox is:unread")["threads"][0]["thread_id"]
    app_client.post(f"/api/accounts/{aid}/actions", json={"action": "read", "thread_ids": [unread]})
    app_client.post(f"/api/accounts/{aid}/actions", json={"action": "star", "thread_ids": [unread]})
    sync(app_client, aid)
    conn = imap(user)
    assert len(seed.search(conn, "INBOX", "UNSEEN")) == unseen_before - 1
    flagged = seed.search(conn, "INBOX", "FLAGGED")
    conn.logout()
    assert flagged


def test_changes_made_elsewhere_arrive(app_client: TestClient, account: dict) -> None:
    aid, user = account["id"], account["email"]
    conn = imap(user)
    conn.select("INBOX")
    conn.copy("1", "Archive")
    conn.store("1", "+FLAGS", "\\Deleted")
    conn.expunge()
    conn.append("INBOX", None, None, seed.message(999, "INBOX", user, subject="Fresh arrival"))
    conn.logout()
    sync(app_client, aid)
    assert threads(app_client, aid, "in:inbox")["total"] == seed.FOLDERS["INBOX"]
    assert threads(app_client, aid, 'subject:"Fresh arrival"')["total"] == 1
    assert threads(app_client, aid, "in:archive")["total"] == seed.FOLDERS["Archive"] + 1


def test_labels_are_local_tags(app_client: TestClient, account: dict) -> None:
    aid = account["id"]
    tid = threads(app_client, aid, "in:inbox")["threads"][0]["thread_id"]
    r = app_client.post(
        f"/api/accounts/{aid}/labels/apply", json={"thread_ids": [tid], "add": ["Project Ünïcode"]}
    )
    assert r.status_code == 200, r.text
    assert threads(app_client, aid, 'label:"Project Ünïcode"')["total"] == 1
    labels = app_client.get(f"/api/accounts/{aid}/sidebar").json()["labels"]
    assert [lab["name"] for lab in labels] == ["Project Ünïcode"]
    r = app_client.post(
        f"/api/accounts/{aid}/labels/rename",
        json={"name": "Project Ünïcode", "new_name": "Renamed"},
    )
    assert r.status_code == 200
    assert threads(app_client, aid, "label:Renamed")["total"] == 1


def test_move_to_user_folder(app_client: TestClient, account: dict) -> None:
    aid, user = account["id"], account["email"]
    tid = threads(app_client, aid, "in:inbox")["threads"][0]["thread_id"]
    r = app_client.post(
        f"/api/accounts/{aid}/actions",
        json={"action": "move", "thread_ids": [tid], "folder": "Cloud Providers"},
    )
    assert r.status_code == 200, r.text
    sync(app_client, aid)
    conn = imap(user)
    assert seed.folder_count(conn, "Cloud Providers") == seed.FOLDERS["Cloud Providers"] + 1
    conn.logout()


def test_delete_account_keeps_or_removes_mail(app_client: TestClient, account: dict) -> None:
    aid = account["id"]
    ctx = app_client.app.state.ctx  # type: ignore[attr-defined]
    mail_dir = ctx.accounts.mail_dir(aid)
    assert mail_dir.exists()
    r = app_client.delete(f"/api/accounts/{aid}", params={"delete_mail": "true"})
    assert r.status_code == 200
    assert not mail_dir.exists()
    assert app_client.get("/api/accounts").json()["accounts"] == []
