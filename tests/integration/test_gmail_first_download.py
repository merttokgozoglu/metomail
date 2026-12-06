"""A Gmail account's first download mirrors INBOX until All Mail catches up.

Gmail's Inbox is a label, so metomail normally syncs All Mail only. All Mail
arrives oldest first, though, and a large account would show an empty inbox
for hours; during the first download INBOX is mirrored too, then retired.

Dovecot stands in for Gmail: the account is switched to the allmail
topology with a plain folder as All Mail and label import off. What is
checked is mbsync and the files: the inbox shows up from the mirror, the
mirror goes once All Mail has every message in it, and retiring it never
reaches the server.
"""

from __future__ import annotations

import dataclasses

import pytest
from fastapi.testclient import TestClient

from metomail.mbsync import FIRST_DOWNLOAD
from tests.conftest import sync
from tests.integration import seed
from tests.integration.conftest import HOST, PASSWORD, PORT, imap, threads

pytestmark = pytest.mark.integration

ALL = "AllMail"


def _raw(mid: str, user: str) -> bytes:
    return (
        f"From: sender@example.test\r\nTo: {user}\r\nSubject: {mid}\r\n"
        f"Message-ID: <{mid}@example.test>\r\nDate: Mon, 1 Jan 2024 10:00:00 +0000\r\n"
        f"\r\nbody of {mid}\r\n"
    ).encode()


def _put(user: str, folder: str, mid: str) -> None:
    conn = imap(user)
    conn.create(f'"{folder}"')
    typ, data = conn.append(f'"{folder}"', None, None, _raw(mid, user))
    assert typ == "OK", data
    conn.logout()


def _gmail_like_account(app_client: TestClient, user: str) -> tuple[str, object]:
    imap_cfg = {"host": HOST, "port": int(PORT or 143), "security": "none", "username": user}
    r = app_client.post(
        "/api/accounts", json={"email": user, "imap": imap_cfg, "password": PASSWORD}
    )
    assert r.status_code == 201, r.text
    ctx = app_client.app.state.ctx  # type: ignore[attr-defined]
    account = ctx.accounts.get(r.json()["id"])
    gmail = dataclasses.replace(
        account, topology="allmail", gmail_labels=False, roles={**account.roles, "all": ALL}
    )
    ctx.accounts.save(gmail)
    svc = ctx.attach(gmail)
    return gmail.id, svc


def _subjects(app_client: TestClient, aid: str, q: str) -> set[str]:
    return {t["subject"] for t in threads(app_client, aid, q)["threads"]}


def test_first_download_mirrors_inbox_then_retires_it(app_client: TestClient, user: str) -> None:
    for folder, mid in (("INBOX", "both"), (ALL, "both"), (ALL, "archived"), ("INBOX", "late")):
        _put(user, folder, mid)
    aid, svc = _gmail_like_account(app_client, user)
    mail_dir = svc.nm.mail_dir

    # First download: INBOX is mirrored and tags the inbox straight away.
    status = sync(app_client, aid)
    assert status["state"] == "idle", status
    assert (mail_dir / FIRST_DOWNLOAD).exists()
    assert (mail_dir / "INBOX" / "cur").is_dir()
    assert _subjects(app_client, aid, "tag:inbox") == {"both", "late"}
    assert _subjects(app_client, aid, "not tag:inbox") == {"archived"}
    # "late" is not in All Mail yet, so the mirror has to stay.
    sync(app_client, aid)
    assert (mail_dir / FIRST_DOWNLOAD).exists()

    # Once All Mail holds every inbox message, the mirror is retired...
    _put(user, ALL, "late")
    status = sync(app_client, aid)
    assert status["state"] == "idle", status
    assert not (mail_dir / FIRST_DOWNLOAD).exists()
    assert not (mail_dir / "INBOX").exists()
    assert _subjects(app_client, aid, "tag:inbox") == {"both", "late"}
    assert _subjects(app_client, aid, "*") == {"both", "archived", "late"}

    # ...without a single deletion reaching the server, now or later.
    sync(app_client, aid)
    conn = imap(user)
    assert seed.folder_count(conn, "INBOX") == 2
    assert seed.folder_count(conn, ALL) == 3
    conn.logout()
    assert not (mail_dir / "INBOX").exists()


def test_accounts_that_synced_before_never_mirror(app_client: TestClient, user: str) -> None:
    _put(user, "INBOX", "one")
    _put(user, ALL, "one")
    aid, svc = _gmail_like_account(app_client, user)
    mail_dir = svc.nm.mail_dir
    sync(app_client, aid)  # first download, retired at once: everything is in All Mail
    assert not (mail_dir / FIRST_DOWNLOAD).exists()
    assert not (mail_dir / "INBOX").exists()
    _put(user, "INBOX", "two")
    _put(user, ALL, "two")
    sync(app_client, aid)
    assert not (mail_dir / "INBOX").exists()  # All Mail has sync state: no new mirror
