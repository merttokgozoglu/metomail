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

from metomail import actions, importer, localstore
from metomail.actions import MAX_ATTEMPTS, run_pending
from metomail.imap import encode_mutf7
from metomail.service import AccountService
from tests.conftest import sync
from tests.integration import seed
from tests.integration.conftest import PASSWORD, imap, threads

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


def _again(svc: AccountService, aid: str) -> None:
    """Upload everything once more, as after a crash or a lost reply: the
    server has it, the queue does not know."""
    ops = svc.store.pending_ops(aid)
    outbox = svc.accounts.dir(aid) / "outbox"
    spooled = {op["id"]: (outbox / op["payload"]["file"]).read_bytes() for op in ops}
    assert run_pending(svc) == (len(ops), 0)
    for op in ops:
        (outbox / op["payload"]["file"]).write_bytes(spooled[op["id"]])
        svc.store.enqueue_op(aid, op["op"], op["payload"])
    svc.store.execute("UPDATE pending_ops SET tried = 1")
    assert run_pending(svc) == (len(ops), 0)


def test_different_mail_is_uploaded_once_each_whatever_it_shares(
    app_client: TestClient, account: dict, tmp_path: Path
) -> None:
    """Two deliveries of one message, two reports of a device with one
    Message-ID and the same size, mail without a Message-ID, and mail with a
    bare CR: each reaches the server, and running the uploads again files
    none of them twice."""
    aid, me = account["id"], account["email"]
    svc = app_client.app.state.ctx.service(aid)  # type: ignore[attr-defined]
    direct = _eml("Imported twice", "imp-twice@old.test")
    mails = [
        direct,
        direct.replace(b"Subject:", b"List-Id: <team.old.test>\nSubject:"),
        _eml("NAS report Monday, disk 41%", "imp-nas@old.test"),
        _eml("NAS report Friday, disk 97%", "imp-nas@old.test"),
        _eml("Imported no id 1", None),
        _eml("Imported no id 2", None),
        _eml("Imported CR", "imp-cr@old.test") + b"a\rb\r\r\nc\n",
    ]
    for n, raw in enumerate(mails):
        _put(tmp_path / "backup" / "Kunden" / "cur" / f"{n}.M1.old:2,S", raw)
    (tmp_path / "backup" / "Kunden" / "new").mkdir()
    assert importer.run_import(svc, tmp_path / "backup").imported == len(mails)
    _again(svc, aid)
    conn = imap(me)
    try:
        assert len(seed.search(conn, "Kunden", "ALL")) == len(mails)
        for subject in ("Monday, disk 41", "Friday, disk 97", "no id 1", "no id 2"):
            assert len(seed.search(conn, "Kunden", f'SUBJECT "{subject}"')) == 1, subject
    finally:
        conn.logout()


def test_folders_the_server_only_seems_to_have_are_created(
    app_client: TestClient, account: dict, tmp_path: Path
) -> None:
    """A parent of folders that holds no mail itself, and a name that LIST
    takes for a pattern matching another folder."""
    aid, me = account["id"], account["email"]
    svc = app_client.app.state.ctx.service(aid)  # type: ignore[attr-defined]
    conn = imap(me)
    try:
        for folder in ("Kunden/ACME", '"Rabatte 50% Aktion"'):
            assert conn.create(folder)[0] == "OK"
        for folder in ("Kunden", "Rabatte 50%"):
            _put(tmp_path / "b" / folder / "cur" / "1.M1.old:2,S", _eml("In " + folder, None))
            (tmp_path / "b" / folder / "new").mkdir()
        assert importer.run_import(svc, tmp_path / "b").imported == 2
        assert run_pending(svc) == (2, 0)
        for folder in ("Kunden", "Rabatte 50%"):
            assert len(seed.search(conn, folder, "ALL")) == 1, folder
    finally:
        conn.logout()


def test_mail_the_server_refuses_is_seen_and_kept(
    app_client: TestClient, account: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A folder the server will not create: the rest goes up, the import says
    what still waits, and the refused message outlives its account."""
    aid, me = account["id"], account["email"]
    monkeypatch.setattr(actions, "RETRY_SECONDS", 0.0)
    ctx = app_client.app.state.ctx  # type: ignore[attr-defined]
    root = ctx.settings.imports / "old"
    # Each name fits, all three in one Maildir++ directory name do not.
    deep = root / ("a" * 100) / ("b" * 100) / ("c" * 100)
    for folder, mid in ((deep, "refused@old.test"), (root / "Fine", "fine@old.test")):
        _put(folder / "cur" / "1.M1.old:2,S", _eml(mid, mid))
        (folder / "new").mkdir()
    r = app_client.post(f"/api/accounts/{aid}/import", json={"source": "old"})
    assert r.status_code == 202, r.text
    ctx.imports.get(aid).thread.join(60)
    url = f"/api/accounts/{aid}/import"
    for _ in range(MAX_ATTEMPTS - 1):
        assert sync(app_client, aid)["state"] == "idle"
    status = app_client.get(url).json()
    assert (status["uploading"], status["refused"], status["whole"]) == (1, 0, True)
    assert "refused to create" in status["waiting"], status
    sync(app_client, aid)
    status = app_client.get(url).json()
    assert (status["uploading"], status["refused"], status["waiting"]) == (0, 1, "")
    assert app_client.get(f"/api/accounts/{aid}").json()["unfiled"] == 1
    conn = imap(me)
    try:
        assert len(seed.search(conn, "Fine", 'HEADER Message-ID "<fine@old.test>"')) == 1
    finally:
        conn.logout()
    r = app_client.delete(f"/api/accounts/{aid}", params={"delete_mail": True})
    assert r.status_code == 200, r.text
    [folder] = importer.scan(Path(r.json()["kept"])).folders
    assert [p.read_bytes().count(b"refused@old.test") > 0 for p, _ in folder.files] == [True]
    assert len(folder.parts) == 3


def test_a_copy_in_two_folders_is_uploaded_to_both(
    app_client: TestClient, account: dict, tmp_path: Path
) -> None:
    aid, me = account["id"], account["email"]
    svc = app_client.app.state.ctx.service(aid)  # type: ignore[attr-defined]
    root = tmp_path / "vmail" / "me" / "Maildir"
    for folder in ("", ".Taxes"):
        _put(root / folder / "cur" / "1.M1.old:2,S", _eml("Bill", "imp-bill@old.test"))
        (root / folder / "new").mkdir()
    assert importer.run_import(svc, tmp_path / "vmail").imported == 2
    assert sync(app_client, aid)["state"] == "idle"
    conn = imap(me)
    try:
        for folder in ("INBOX", "Taxes"):
            query = 'HEADER Message-ID "<imp-bill@old.test>"'
            assert len(seed.search(conn, folder, query)) == 1, folder
    finally:
        conn.logout()
    assert importer.run_import(svc, tmp_path / "vmail").imported == 0


def test_a_folder_deleted_on_the_server_comes_back_from_a_backup(
    app_client: TestClient, account: dict, tmp_path: Path
) -> None:
    """mbsync keeps its copies here: they are no proof that the server has it."""
    aid, me = account["id"], account["email"]
    svc = app_client.app.state.ctx.service(aid)  # type: ignore[attr-defined]
    raw = _eml("In the old folder", "gone-folder@old.test")
    conn = imap(me)
    conn.create("Projekt")
    conn.append("Projekt", None, None, raw)
    assert sync(app_client, aid)["error_kind"] == ""
    conn.delete("Projekt")
    conn.logout()
    assert sync(app_client, aid)["error_kind"] == "partial"
    _put(tmp_path / "b" / "Projekt" / "cur" / "1.M1.old:2,S", raw)
    (tmp_path / "b" / "Projekt" / "new").mkdir()
    assert importer.run_import(svc, tmp_path / "b").imported == 1
    sync(app_client, aid)
    conn = imap(me)
    try:
        assert len(seed.search(conn, "Projekt", "ALL")) == 1
    finally:
        conn.logout()


def test_a_first_import_is_whole_while_its_uploads_come_back(
    app_client: TestClient, account: dict, tmp_path: Path
) -> None:
    aid = account["id"]
    svc = app_client.app.state.ctx.service(aid)  # type: ignore[attr-defined]
    for i in range(5):
        _put(tmp_path / "b" / "Neu" / "cur" / f"{i}.M1.old:2,S", _eml(f"n{i}", f"n{i}@old.test"))
    (tmp_path / "b" / "Neu" / "new").mkdir()
    assert importer.run_import(svc, tmp_path / "b").whole
    assert run_pending(svc) == (5, 0)  # up, and not down again yet
    report = importer.run_import(svc, tmp_path / "b")
    assert (report.duplicates, report.gone, report.whole) == (5, 0, True)
    assert sync(app_client, aid)["state"] == "idle"
    report = importer.run_import(svc, tmp_path / "b")
    assert (report.duplicates, report.gone, report.whole) == (5, 0, True)


def test_a_refused_change_of_server_changes_nothing(app_client: TestClient, account: dict) -> None:
    aid = account["id"]
    store = app_client.app.state.ctx.store  # type: ignore[attr-defined]
    store.mark_imported(aid, "sha256:1", "inbox", "c", None)
    smtp = {"host": "no-such-host.invalid", "port": 465, "security": "ssl", "username": "x"}
    server = {**account["imap"], "username": "other-" + account["imap"]["username"]}
    r = app_client.patch(f"/api/accounts/{aid}", json={"imap": server, "smtp": smtp})
    assert r.status_code == 422, r.text
    assert store.imported(aid, ["sha256:1"]) and not store.get_meta(f"partial:{aid}")


def test_removing_an_account_while_it_uploads_loses_nothing(
    app_client: TestClient, account: dict, tmp_path: Path
) -> None:
    aid, me = account["id"], account["email"]
    ctx = app_client.app.state.ctx  # type: ignore[attr-defined]
    svc = ctx.service(aid)
    n = 400
    for i in range(n):
        _put(tmp_path / "b" / "Work" / "cur" / f"{i}.M1.old:2,S", _eml(f"m{i}", f"m{i}@old.test"))
    (tmp_path / "b" / "Work" / "new").mkdir()
    assert importer.run_import(svc, tmp_path / "b").imported == n
    ctx.engine.get(aid).start()  # as in the running server
    deadline = time.time() + 30
    while svc.store.count_pending_ops(aid) > n - 20 and time.time() < deadline:
        time.sleep(0.05)
    r = app_client.delete(f"/api/accounts/{aid}")
    assert r.status_code == 200, r.text
    kept = Path(r.json()["kept"]) if r.json()["kept"] else None
    left = (
        {p.read_bytes() for f in importer.scan(kept).folders for p, _ in f.files} if kept else set()
    )
    conn = imap(me)
    try:
        there = len(seed.search(conn, "Work", "ALL"))
    finally:
        conn.logout()
    # Every message is on the server or in what was kept; the one that was
    # going up at that moment may be in both.
    assert n <= there + len(left) <= n + 1, (there, len(left))


def test_a_kept_archive_never_goes_to_a_server_added_for_its_address(
    app_client: TestClient, account: dict
) -> None:
    ctx = app_client.app.state.ctx  # type: ignore[attr-defined]
    me = account["email"]
    app_client.delete(f"/api/accounts/{account['id']}", params={"delete_mail": True})
    r = app_client.post("/api/accounts/local", json={"email": me})
    archive = ctx.service(r.json()["id"])
    localstore.deliver(archive.nm.mail_dir, "INBOX", _eml("Archived", "archived@old.test"))
    assert app_client.delete(f"/api/accounts/{archive.account.id}").status_code == 200
    server = {"host": account["imap"]["host"], "port": account["imap"]["port"]}
    server |= {"security": account["imap"]["security"], "username": me}
    body = {"email": me, "imap": server, "smtp": None, "password": PASSWORD}
    r = app_client.post("/api/accounts", json=body)
    assert r.status_code == 201, r.text
    assert sync(app_client, r.json()["id"])["state"] == "idle"
    conn = imap(me)
    try:
        assert seed.search(conn, "INBOX", 'HEADER Message-ID "<archived@old.test>"') == []
    finally:
        conn.logout()
