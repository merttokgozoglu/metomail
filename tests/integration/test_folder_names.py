"""Folders with names that are not ASCII, as servers in most languages have.

A server spells them in modified UTF-7 ("G&APY-nderilmi&AV8-"), isync 1.5 and
later in UTF-8, on disk and in its patterns. metomail took the server's
spelling for both: Sent and Trash of a Turkish or French server had no view,
moves out of such folders were refused, and a Gmail account whose All Mail is
called "Tüm Postalar" never synced any mail.
"""

from __future__ import annotations

import dataclasses
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from metomail import importer
from metomail.imap import encode_mutf7
from metomail.mbsync import local_part
from tests.conftest import sync
from tests.integration import seed
from tests.integration.conftest import HOST, PASSWORD, PORT, imap

pytestmark = pytest.mark.integration

SENT, TRASH = "Gönderilmiş Öğeler", "Silinmiş Öğeler"
WORK = "Müşteri A&B"


def _put(user: str, folder: str, mid: str) -> None:
    name = f'"{encode_mutf7(folder)}"'
    conn = imap(user)
    conn.create(name)
    raw = f"From: a@x.test\r\nTo: {user}\r\nSubject: {mid}\r\nMessage-ID: <{mid}@x.test>\r\n"
    typ, data = conn.append(name, None, None, f"{raw}\r\n{mid}\r\n".encode())
    assert typ == "OK", data
    conn.logout()


def _account(app_client: TestClient, user: str, **changes: object) -> str:
    server = {"host": HOST, "port": int(PORT or 143), "security": "none", "username": user}
    r = app_client.post("/api/accounts", json={"email": user, "imap": server, "password": PASSWORD})
    assert r.status_code == 201, r.text
    ctx = app_client.app.state.ctx  # type: ignore[attr-defined]
    account = ctx.accounts.get(r.json()["id"])
    roles = {**account.roles, **changes.pop("roles", {})}  # type: ignore[dict-item]
    changed = dataclasses.replace(account, roles=roles, **changes)
    ctx.accounts.save(changed)
    ctx.attach(changed)
    return changed.id


def _there(user: str, folder: str, mid: str) -> int:
    conn = imap(user)
    try:
        query = f'HEADER Message-ID "<{mid}@x.test>"'
        return len(seed.search(conn, encode_mutf7(folder), query))
    finally:
        conn.logout()


def test_folders_in_any_language_have_their_views_and_take_moves(
    app_client: TestClient, user: str
) -> None:
    for folder, mid in ((SENT, "sent"), ("INBOX", "bin-me"), (WORK, "work"), ("INBOX", "keep")):
        _put(user, folder, mid)
    _put(user, TRASH, "binned")
    roles = {"sent": encode_mutf7(SENT), "trash": encode_mutf7(TRASH)}
    aid = _account(app_client, user, roles=roles)
    assert sync(app_client, aid)["state"] == "idle"
    svc = app_client.app.state.ctx.service(aid)  # type: ignore[attr-defined]
    assert svc.nm.count("tag:sent and id:sent@x.test") == 1
    assert svc.nm.count("tag:deleted and id:binned@x.test", include_excluded=True) == 1
    folders = {
        f["display"]: f["name"]
        for f in app_client.get(f"/api/accounts/{aid}/sidebar").json()["folders"]
    }
    assert WORK in folders and SENT not in folders  # Sent is a view of its own

    def act(action: str, mid: str, source: str) -> None:
        body = {"action": action, "message_ids": [f"{mid}@x.test"], "source": source}
        r = app_client.post(f"/api/accounts/{aid}/actions", json=body)
        assert r.status_code == 200, r.text
        assert sync(app_client, aid)["state"] == "idle"

    act("trash", "bin-me", "inbox")
    assert (_there(user, "INBOX", "bin-me"), _there(user, TRASH, "bin-me")) == (0, 1)
    act("inbox", "bin-me", "trash")
    assert (_there(user, "INBOX", "bin-me"), _there(user, TRASH, "bin-me")) == (1, 0)
    # Out of a folder of the user's own.
    act("trash", "work", f"folder:{folders[WORK]}")
    assert (_there(user, WORK, "work"), _there(user, TRASH, "work")) == (0, 1)


def test_an_import_finds_the_mail_in_folders_of_any_language(
    app_client: TestClient, user: str, tmp_path: Path
) -> None:
    """The account's own Sent mail is not uploaded again, and mail that is only
    in its Trash comes back."""
    _put(user, SENT, "sent")
    _put(user, "INBOX", "here")
    _put(user, TRASH, "binned")
    roles = {"sent": encode_mutf7(SENT), "trash": encode_mutf7(TRASH)}
    aid = _account(app_client, user, roles=roles)
    assert sync(app_client, aid)["state"] == "idle"
    svc = app_client.app.state.ctx.service(aid)  # type: ignore[attr-defined]
    files = {SENT: ["sent"], "INBOX": ["here", "binned"], WORK: ["new"]}
    for folder, mids in files.items():
        for i, mid in enumerate(mids):
            path = tmp_path / "old" / folder / "cur" / f"170000000{i}.M1.old:2,S"
            path.parent.mkdir(parents=True, exist_ok=True)
            head = f"From: a@x.test\nTo: {user}\nSubject: {mid}\nMessage-ID: <{mid}@x.test>\n"
            path.write_text(f"{head}\n{mid}\n")
            os.utime(path, (1_700_000_000, 1_700_000_000))
        (tmp_path / "old" / folder / "new").mkdir()
    report = importer.run_import(svc, tmp_path / "old")
    assert (report.imported, report.duplicates) == (2, 2), report.to_dict()
    for _ in range(2):  # up, and down again
        assert sync(app_client, aid)["state"] == "idle"
    assert _there(user, SENT, "sent") == 1
    assert _there(user, "INBOX", "binned") == 1
    assert _there(user, WORK, "new") == 1
    # isync before 1.5 names the folder on disk as the server does.
    assert svc.nm.count(f'folder:"{local_part(WORK)}"') == 1


@pytest.mark.parametrize("since", ["new", "before 1.4.2"])
def test_servers_that_keep_every_folder_below_inbox(app_client: TestClient, since: str) -> None:
    """Courier and most shared hosting: "INBOX.Sent" is "Sent" on disk."""
    import uuid

    user = f"courier-{uuid.uuid4().hex[:8]}@example.test"
    raw = "From: a@x.test\r\nSubject: {0}\r\nMessage-ID: <{0}@x.test>\r\n\r\n{0}\r\n"
    conn = imap(user)
    mails = {"INBOX": "in", "INBOX.Sent": "sent", "INBOX.Trash": "binned", "INBOX.Work.Old": "work"}
    for folder, mid in mails.items():
        conn.create(folder)
        assert conn.append(folder, None, None, raw.format(mid).encode())[0] == "OK"
    conn.logout()
    changes = {} if since == "new" else {"prefix": None}
    aid = _account(app_client, user, **changes)
    assert sync(app_client, aid)["state"] == "idle"
    svc = app_client.app.state.ctx.service(aid)  # type: ignore[attr-defined]
    assert svc.account.prefix == "INBOX."
    assert svc.accounts.get(aid).prefix == "INBOX."
    assert svc.nm.count("tag:sent and id:sent@x.test") == 1
    assert svc.nm.count("tag:deleted and id:binned@x.test", include_excluded=True) == 1
    names = [f["name"] for f in app_client.get(f"/api/accounts/{aid}/sidebar").json()["folders"]]
    assert "Work/Old" in names and "Sent" not in names

    def where(mid: str) -> list[str]:
        conn = imap(user)
        try:
            query = f'HEADER Message-ID "<{mid}@x.test>"'
            folders = ("INBOX", "INBOX.Archive", "INBOX.Trash", "INBOX.Work.Old")
            return [f for f in folders if seed.search(conn, f, query)]
        finally:
            conn.logout()

    def act(mid: str, **body: str) -> None:
        r = app_client.post(
            f"/api/accounts/{aid}/actions", json={"message_ids": [f"{mid}@x.test"], **body}
        )
        assert r.status_code == 200, r.text
        assert sync(app_client, aid)["state"] == "idle"

    act("in", action="move", folder="Work/Old", source="inbox")
    assert where("in") == ["INBOX.Work.Old"]
    act("work", action="trash", source="folder:Work/Old")
    assert where("work") == ["INBOX.Trash"]
    act("in", action="move", folder="Archive", source="folder:Work/Old")
    assert where("in") == ["INBOX.Archive"]


def test_every_folder_offered_for_a_move_can_be_moved_to(app_client: TestClient, user: str) -> None:
    _put(user, "INBOX", "one")
    _put(user, "Arşiv", "old")
    aid = _account(app_client, user, roles={"archive": encode_mutf7("Arşiv")})
    assert sync(app_client, aid)["state"] == "idle"
    folders = app_client.get(f"/api/accounts/{aid}").json()["role_folders"]
    body = {"action": "move", "message_ids": ["one@x.test"], "source": "inbox"}
    r = app_client.post(f"/api/accounts/{aid}/actions", json={**body, "folder": folders["archive"]})
    assert r.status_code == 200, r.text
    assert sync(app_client, aid)["state"] == "idle"
    assert _there(user, "Arşiv", "one") == 1


def test_an_odd_name_is_spelled_so_that_the_server_takes_it(
    app_client: TestClient, user: str
) -> None:
    """A control character was sent as it is and refused."""
    _put(user, "INBOX", "file-me")
    aid = _account(app_client, user, roles={"archive": encode_mutf7("Odd\x7fName")})
    assert sync(app_client, aid)["state"] == "idle"
    body = {"action": "archive", "message_ids": ["file-me@x.test"], "source": "inbox"}
    assert app_client.post(f"/api/accounts/{aid}/actions", json=body).status_code == 200
    assert sync(app_client, aid)["state"] == "idle"
    assert (_there(user, "INBOX", "file-me"), _there(user, "Odd\x7fName", "file-me")) == (0, 1)


def test_a_gmail_account_in_any_language_syncs(app_client: TestClient, user: str) -> None:
    for mid in ("one", "two"):
        _put(user, "Tüm Postalar", mid)
    _put(user, "INBOX", "two")
    roles = {"all": encode_mutf7("Tüm Postalar")}
    aid = _account(app_client, user, topology="allmail", gmail_labels=False, roles=roles)
    status = sync(app_client, aid)
    assert status["state"] == "idle", status
    svc = app_client.app.state.ctx.service(aid)  # type: ignore[attr-defined]
    assert svc.nm.count("*") == 2
    assert not (svc.nm.mail_dir / "INBOX").exists()  # the mirror went: all of it is in All Mail


def test_an_all_mail_that_1_4_1_did_not_find_is_a_first_download(
    app_client: TestClient, user: str
) -> None:
    """1.4.1 took the inbox for all there was, and noted the download as over."""
    from metomail import mbsync
    from metomail.mbsync import DOWNLOADING, OVER_141

    _put(user, "Tüm Postalar", "one")
    roles = {"all": encode_mutf7("Tüm Postalar")}
    aid = _account(app_client, user, topology="allmail", gmail_labels=False, roles=roles)
    worker = app_client.app.state.ctx.engine.get(aid)  # type: ignore[attr-defined]
    mail_dir = worker.svc.nm.mail_dir
    mail_dir.mkdir(parents=True, exist_ok=True)
    (mail_dir / mbsync.FIRST_DOWNLOAD).touch()
    (mail_dir / DOWNLOADING).write_text(str(OVER_141))
    assert worker._first_download_running()
    assert sync(app_client, aid)["state"] == "idle"
    assert not worker._first_download_running()
