"""Importing a backup into an IMAP account puts it on the server first.

The messages are uploaded (APPEND) by the queue, into the folders their roles
name, keeping read and starred state and the day they arrived; mbsync then
brings them down. Importing the same backup again uploads nothing.
"""

from __future__ import annotations

import imaplib
import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from metomail import importer
from metomail.actions import run_pending
from metomail.imap import encode_mutf7
from tests.conftest import sync
from tests.integration import seed
from tests.integration.conftest import imap, threads

pytestmark = pytest.mark.integration

ARRIVED = time.mktime((2019, 6, 1, 12, 0, 0, 0, 0, -1))


def _eml(subject: str, mid: str | None) -> bytes:
    head = f"Message-ID: <{mid}>\n" if mid else ""
    return (
        f"From: old@friend.test\nTo: me@x.test\nSubject: {subject}\n{head}"
        f"Date: Sat, 1 Jun 2019 12:00:00 +0000\n\n{subject}\n"
    ).encode()


def _put(path: Path, raw: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    os.utime(path, (ARRIVED, ARRIVED))


def _backup(root: Path) -> Path:
    """A Maildir++ backup of a server that is gone."""
    _put(root / "cur" / "1.M1.old:2,S", _eml("Imported read", "imp-read@old.test"))
    _put(root / "cur" / "2.M1.old:2,FS", _eml("Imported starred", "imp-star@old.test"))
    _put(root / "new" / "3.M1.old", _eml("Imported unread", "imp-unread@old.test"))
    _put(root / ".Sent" / "cur" / "4.M1.old:2,S", _eml("Imported sent", None))
    (root / ".Sent" / "new").mkdir()
    _put(root / ".Projeler" / "cur" / "5.M1.old:2,S", _eml("Imported plan", "imp-plan@old.test"))
    (root / ".Projeler" / "new").mkdir()
    (root / "tmp").mkdir()
    return root


def _flags(conn: imaplib.IMAP4, folder: str, mid: str) -> str:
    uids = seed.search(conn, folder, f'HEADER Message-ID "<{mid}>"')
    assert len(uids) == 1, (folder, mid, uids)
    typ, data = conn.fetch(uids[0], "(FLAGS INTERNALDATE)")
    assert typ == "OK"
    return data[0].decode() if isinstance(data[0], bytes) else str(data[0])


def test_a_backup_is_uploaded_to_the_server(
    app_client: TestClient, account: dict, tmp_path: Path
) -> None:
    aid, me = account["id"], account["email"]
    ctx = app_client.app.state.ctx  # type: ignore[attr-defined]
    svc = ctx.service(aid)
    _backup(ctx.settings.imports / "old-server")

    r = app_client.post(f"/api/accounts/{aid}/import", json={"source": "old-server"})
    assert r.status_code == 202, r.text
    ctx.imports.get(aid).thread.join(60)
    report = app_client.get(f"/api/accounts/{aid}/import").json()
    assert report["state"] == "done" and report["imported"] == 5, report
    assert report["queued"] is True

    status = sync(app_client, aid)
    assert status["state"] == "idle", status
    assert svc.store.count_pending_ops(aid) == 0

    conn = imap(me)
    try:
        assert seed.folder_count(conn, "INBOX") == seed.FOLDERS["INBOX"] + 3
        assert seed.folder_count(conn, "Sent") == seed.FOLDERS["Sent"] + 1
        assert seed.folder_count(conn, encode_mutf7("Projeler")) == 1
        read = _flags(conn, "INBOX", "imp-read@old.test")
        assert "\\Seen" in read and "\\Flagged" not in read
        assert "01-Jun-2019" in read  # the day it arrived, not the day of the import
        assert "\\Flagged" in _flags(conn, "INBOX", "imp-star@old.test")
        assert "\\Seen" not in _flags(conn, "INBOX", "imp-unread@old.test")
    finally:
        conn.logout()

    # mbsync brought them down: the mailbox shows them like any other mail.
    assert threads(app_client, aid, "subject:Imported")["total"] == 5
    assert threads(app_client, aid, "is:unread subject:Imported")["total"] == 1
    assert threads(app_client, aid, "is:starred subject:Imported")["total"] == 1

    # The same backup again uploads nothing, also the Sent copy without a Message-ID.
    report = importer.run_import(svc, ctx.settings.imports / "old-server")
    assert (report.imported, report.duplicates) == (0, 5), report.to_dict()
    assert svc.store.count_pending_ops(aid) == 0
    sync(app_client, aid)
    conn = imap(me)
    try:
        assert seed.folder_count(conn, "INBOX") == seed.FOLDERS["INBOX"] + 3
        assert seed.folder_count(conn, "Sent") == seed.FOLDERS["Sent"] + 1
    finally:
        conn.logout()


def test_mail_the_account_already_has_is_not_uploaded_again(
    app_client: TestClient, account: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A backup of this very mailbox (its own Maildir, as mbsync wrote it):
    every message is recognised by its Message-ID, quoted ones included."""
    aid, me = account["id"], account["email"]
    ctx = app_client.app.state.ctx  # type: ignore[attr-defined]
    svc = ctx.service(aid)
    monkeypatch.setattr(importer, "SETTLE_SECONDS", 0)  # mbsync wrote them just now
    report = importer.run_import(svc, svc.nm.mail_dir)
    assert report.state == "done", report.to_dict()
    assert report.kind == "maildir"
    assert (report.imported, report.duplicates) == (0, sum(seed.FOLDERS.values()))
    assert svc.store.count_pending_ops(aid) == 0
    conn = imap(me)
    try:
        for folder, count in seed.FOLDERS.items():
            assert seed.folder_count(conn, folder) == count, folder
    finally:
        conn.logout()


def test_two_deliveries_of_one_message_are_both_uploaded_once(
    app_client: TestClient, account: dict, tmp_path: Path
) -> None:
    """One Message-ID, two different files (directly and through a list): both
    reach the server, and a rerun of the queued uploads files neither twice."""
    aid, me = account["id"], account["email"]
    ctx = app_client.app.state.ctx  # type: ignore[attr-defined]
    svc = ctx.service(aid)
    direct = _eml("Imported twice", "imp-twice@old.test")
    via_list = direct.replace(b"Subject:", b"List-Id: <team.old.test>\nSubject:")
    root = tmp_path / "backup"
    _put(root / "cur" / "1.M1.old:2,S", direct)
    _put(root / "cur" / "2.M1.old:2,S", via_list)
    (root / "new").mkdir()
    assert importer.run_import(svc, root).imported == 2
    ops = svc.store.pending_ops(aid)
    spooled = {
        op["payload"]["file"]: (
            svc.accounts.dir(aid) / "outbox" / op["payload"]["file"]
        ).read_bytes()
        for op in ops
    }
    assert run_pending(svc) == (2, 0)
    # The same uploads again, as after a crash before they were marked done.
    for op in ops:
        path = svc.accounts.dir(aid) / "outbox" / op["payload"]["file"]
        path.write_bytes(spooled[op["payload"]["file"]])
        svc.store.enqueue_op(aid, "append", op["payload"])
    assert run_pending(svc) == (2, 0)
    conn = imap(me)
    try:
        assert len(seed.search(conn, "INBOX", 'HEADER Message-ID "<imp-twice@old.test>"')) == 2
    finally:
        conn.logout()
