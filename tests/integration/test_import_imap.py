"""Importing a backup into an IMAP account puts it on the server first.

The messages are uploaded (APPEND) by the queue, into the folders their roles
name, keeping read and starred state and the day they arrived; mbsync then
brings them down. Importing the same backup again uploads nothing.
"""

from __future__ import annotations

import imaplib
import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from metomail import actions, importer, localstore, mbsync
from metomail.actions import MAX_ATTEMPTS, run_pending
from metomail.imap import encode_mutf7
from metomail.service import AccountService
from tests.conftest import sync
from tests.integration import seed
from tests.integration.conftest import HOST, PASSWORD, PORT, imap, threads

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

    # The next sync follows at once, and brings them down: the mailbox shows
    # them like any other mail.
    assert ctx.engine.get(aid)._wake.is_set()
    assert sync(app_client, aid)["state"] == "idle"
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


def test_another_mail_with_its_message_id_is_no_proof_that_mail_is_there(
    app_client: TestClient, account: dict, tmp_path: Path
) -> None:
    """Two reports of one device. The folder with the one was deleted on the
    server and made again; the other, never imported, was taken for it."""
    aid, me = account["id"], account["email"]
    svc = app_client.app.state.ctx.service(aid)  # type: ignore[attr-defined]
    monday, friday = (_eml(f"Report {d}", "nas@old.test") for d in ("Monday", "Friday"))
    conn = imap(me)
    conn.create("Reports")
    conn.append("Reports", None, None, monday)
    conn.append("INBOX", None, None, friday)
    assert sync(app_client, aid)["state"] == "idle"
    _put(tmp_path / "b" / "Reports" / "cur" / "1.M1.old:2,S", monday)
    (tmp_path / "b" / "Reports" / "new").mkdir()
    report = importer.run_import(svc, tmp_path / "b")
    assert (report.duplicates, report.whole) == (1, True)
    conn.delete("Reports")
    time.sleep(1.1)  # for another UIDVALIDITY
    conn.create("Reports")
    conn.logout()
    assert sync(app_client, aid)["error_kind"] == "partial"
    shutil.move(tmp_path / "b" / "Reports", tmp_path / "b" / "Kept")
    report = importer.run_import(svc, tmp_path / "b")
    assert (report.gone, report.whole) == (1, False), report.to_dict()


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


# --- mail that comes to the server meanwhile ------------------------------------


def _mail(mid: str) -> bytes:
    return _eml(mid, f"{mid}@late.test")


def _late_backup(root: Path, mids: list[str]) -> Path:
    for i, mid in enumerate(mids):
        _put(root / "cur" / f"17000000{i:02}.M1.old:2,S", _mail(mid))
    (root / "new").mkdir(parents=True, exist_ok=True)
    return root


def _copies(user: str, mids: list[str], folders: tuple[str, ...]) -> list[tuple[int, ...]]:
    conn = imap(user)
    try:
        return [
            tuple(
                len(seed.search(conn, f, f'HEADER Message-ID "<{mid}@late.test>"')) for f in folders
            )
            for mid in mids
        ]
    finally:
        conn.logout()


def _mbsync(svc: AccountService, aid: str) -> None:
    """What a sync does before it indexes."""
    config = mbsync.write_config(svc.account, svc.accounts)
    subprocess.run(["mbsync", "-c", str(config), aid], check=True, capture_output=True)


@pytest.mark.parametrize("how", ["new on the server", "moved there", "read there"])
def test_mail_the_index_does_not_know_yet_is_not_uploaded(
    app_client: TestClient, account: dict, tmp_path: Path, how: str
) -> None:
    """What is here is behind the server between two syncs, and during one the
    index is behind what is here. 1.5.0 uploaded all such mail once more."""
    aid, me = account["id"], account["email"]
    svc = app_client.app.state.ctx.service(aid)  # type: ignore[attr-defined]
    mids = ["m0", "m1", "m2"]
    conn = imap(me)
    for mid in mids:
        conn.append("INBOX", None, None, _mail(mid))
    if how != "new on the server":
        assert sync(app_client, aid)["state"] == "idle"
        for mid in mids:
            [uid] = seed.search(conn, "INBOX", f'HEADER Message-ID "<{mid}@late.test>"')
            conn.select("INBOX")
            if how == "moved there":
                conn._simple_command("MOVE", uid, "Archive")  # type: ignore[attr-defined]
            else:
                conn.store(uid, "+FLAGS.SILENT", "\\Seen")
        _mbsync(svc, aid)
    conn.logout()
    report = importer.run_import(svc, _late_backup(tmp_path / "b", [*mids, "new"]))
    assert report.state == "done", report.to_dict()
    for _ in range(2):
        assert sync(app_client, aid)["state"] == "idle"
    where = (0, 1) if how == "moved there" else (1, 0)
    assert _copies(me, [*mids, "new"], ("INBOX", "Archive")) == [where] * 3 + [(1, 0)]
    assert svc.store.count_pending_ops(aid) == 0
    again = importer.run_import(svc, tmp_path / "b")
    assert (again.imported, again.gone, again.whole) == (0, 0, True), again.to_dict()


def test_an_import_again_beside_a_sync_misses_nothing(
    app_client: TestClient, account: dict, tmp_path: Path
) -> None:
    """Read on another device, a file has another name than the index says: the
    import said that the mail was deleted here."""
    aid, me = account["id"], account["email"]
    svc = app_client.app.state.ctx.service(aid)  # type: ignore[attr-defined]
    root = _late_backup(tmp_path / "b", ["m0", "m1", "m2"])
    for path in list((root / "cur").iterdir()):
        path.rename(path.with_name(path.name.replace(":2,S", ":2,")))
    assert importer.run_import(svc, root).imported == 3
    for _ in range(2):
        sync(app_client, aid)
    conn = imap(me)
    conn.select("INBOX")
    conn.store("1:*", "+FLAGS.SILENT", "\\Seen")
    conn.logout()
    _mbsync(svc, aid)
    report = importer.run_import(svc, root)
    assert (report.duplicates, report.gone, report.whole) == (3, 0, True), report.to_dict()


def test_an_import_beside_a_running_sync_uploads_only_what_is_missing(
    app_client: TestClient, account: dict, tmp_path: Path
) -> None:
    aid, me = account["id"], account["email"]
    svc = app_client.app.state.ctx.service(aid)  # type: ignore[attr-defined]
    mids = [f"m{i}" for i in range(60)]
    conn = imap(me)
    for mid in mids:
        conn.append("INBOX", None, None, _mail(mid))
    assert sync(app_client, aid)["state"] == "idle"
    conn.select("INBOX")
    conn.store("1:*", "+FLAGS.SILENT", "\\Seen")
    conn.logout()
    thread = threading.Thread(target=sync, args=(app_client, aid))
    thread.start()
    assert importer.run_import(svc, _late_backup(tmp_path / "b", [*mids, "new"])).state == "done"
    thread.join()
    for _ in range(2):
        assert sync(app_client, aid)["state"] == "idle"
    assert _copies(me, [*mids, "new"], ("INBOX",)) == [(1,)] * 61


def test_another_mail_server_takes_back_what_the_import_said(
    app_client: TestClient, account: dict
) -> None:
    aid, me = account["id"], account["email"]
    ctx = app_client.app.state.ctx  # type: ignore[attr-defined]
    svc = ctx.service(aid)
    _late_backup(ctx.settings.imports / "old", ["only"])
    url = f"/api/accounts/{aid}/import"
    assert app_client.post(url, json={"source": "old"}).status_code == 202
    ctx.imports.get(aid).thread.join(60)
    sync(app_client, aid)
    assert app_client.get(url).json()["whole"]
    other = "x" + me
    seed.connect(HOST, int(PORT or 143), other, PASSWORD).logout()
    server = {"host": HOST, "port": int(PORT or 143), "security": "none", "username": other}
    change = {"imap": server, "password": PASSWORD}
    # Not while an import looks at the one and uploads to the other.
    running = importer.Importer(svc, importer.scan(ctx.settings.imports / "old"))
    running.acquire()
    assert app_client.patch(f"/api/accounts/{aid}", json=change).status_code == 409
    assert ctx.accounts.get(aid).server.username == me
    running._release()
    assert app_client.patch(f"/api/accounts/{aid}", json=change).status_code == 200
    status = app_client.get(url).json()
    assert not status["whole"] and "server was changed" in status["errors"][-1], status


# --- uploads that take more than one sync ----------------------------------------

SEEDED = "seed1@test.invalid"


def _where(user: str, mid: str) -> list[str]:
    """The folders that have a message."""
    conn = imap(user)
    try:
        search = f'HEADER Message-ID "<{mid}>"'
        there = ("INBOX", "Archive", "Trash")
        return [f for f in there if conn.select(f)[0] == "OK" and seed.search(conn, f, search)]
    finally:
        conn.logout()


def _uploaded(client: TestClient, aid: str, svc: AccountService) -> None:
    for _ in range(12):
        if not svc.store.count_pending_ops(aid):
            break
        assert sync(client, aid)["state"] == "idle"
    assert svc.store.count_pending_ops(aid) == 0


def _file(root: Path, folder: str, name: str, raw: bytes) -> None:
    _put(root / folder / "cur" / f"{name}.M1.old:2,S", raw)
    (root / folder / "new").mkdir(exist_ok=True)


def _queued_by_150(svc: AccountService, aid: str) -> None:
    for op in svc.store.pending_ops(aid, imports=True):
        payload = {k: v for k, v in op["payload"].items() if k != "again"}
        svc.store.execute(
            "UPDATE pending_ops SET payload = ? WHERE id = ?", (json.dumps(payload), op["id"])
        )


@pytest.mark.parametrize(
    "how", ["one a sync", "refused once", "answer lost", "queued by 1.5.0", "answer lost, 1.5.0"]
)
def test_what_is_imported_twice_goes_up_twice_in_any_number_of_syncs(
    app_client: TestClient,
    account: dict,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    how: str,
) -> None:
    """Two deliveries of a message, and one filed in two folders. What an
    earlier sync had uploaded was taken for the one that was still to go."""
    aid, me = account["id"], account["email"]
    svc = app_client.app.state.ctx.service(aid)  # type: ignore[attr-defined]
    listed = _mail("two").replace(b"Subject:", b"List-Id: <team.late.test>\nSubject:")
    _file(tmp_path / "b", "Lists", "1", _mail("two"))
    _file(tmp_path / "b", "Lists", "2", listed)
    _file(tmp_path / "b", "Kunden", "1", _mail("bill"))
    _file(tmp_path / "b", "Steuer", "1", _mail("bill"))
    append, refused = actions.WriteClient.append, set()

    def once(self: actions.WriteClient, folder: str, raw: bytes, *rest: object) -> None:
        if how.startswith("answer lost"):
            append(self, folder, raw, *rest)  # type: ignore[arg-type]
            if raw in (_mail("two"), _mail("bill")) and raw not in refused:
                refused.add(raw)
                raise imaplib.IMAP4.abort("socket error: EOF")
            return
        if how != "refused once":
            time.sleep(0.2)
        elif (folder == "Kunden" or b"List-Id" in raw) and folder not in refused:
            refused.add(folder)
            raise actions.ImapError("The server refused to store the message: busy", "protocol")
        append(self, folder, raw, *rest)  # type: ignore[arg-type]

    monkeypatch.setattr(actions.WriteClient, "append", once)
    if how.startswith(("refused once", "answer lost")):
        monkeypatch.setattr(actions, "RETRY_SECONDS", 0.0)
    else:
        monkeypatch.setattr(actions, "IMPORT_SECONDS", 0.1)
    assert importer.run_import(svc, tmp_path / "b").imported == 4
    if how.endswith("1.5.0"):
        _queued_by_150(svc, aid)
    _uploaded(app_client, aid, svc)
    assert _copies(me, ["two"], ("Lists",)) == [(2,)]
    assert _copies(me, ["bill"], ("Kunden", "Steuer")) == [(1, 1)]


def test_mail_filed_in_a_second_folder_since_goes_there_from_a_queue_of_150(
    app_client: TestClient, account: dict, tmp_path: Path
) -> None:
    aid, me = account["id"], account["email"]
    svc = app_client.app.state.ctx.service(aid)  # type: ignore[attr-defined]
    conn = imap(me)
    conn.append("INBOX", None, None, _mail("bill"))
    conn.logout()
    sync(app_client, aid)
    _file(tmp_path / "b", "INBOX", "1", _mail("bill"))
    assert importer.run_import(svc, tmp_path / "b").imported == 0
    _file(tmp_path / "b", "Steuer", "1", _mail("bill"))
    assert importer.run_import(svc, tmp_path / "b").imported == 1
    _queued_by_150(svc, aid)
    _uploaded(app_client, aid, svc)
    assert _copies(me, ["bill"], ("INBOX", "Steuer")) == [(1, 1)]


@pytest.mark.parametrize("odd", ["the search", "a Message-ID"])
def test_a_server_that_cannot_say_whether_it_has_a_message_gets_it(
    app_client: TestClient,
    account: dict,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    odd: str,
) -> None:
    aid = account["id"]
    svc = app_client.app.state.ctx.service(aid)  # type: ignore[attr-defined]
    raw = _mail("odd") if odd == "the search" else _mail("odd").replace(b"<odd@", b"<o\0dd@")
    _file(tmp_path / "b", "Alt", "1", raw)
    uid = imaplib.IMAP4.uid

    def refused(self: imaplib.IMAP4, command: str, *args: str) -> object:
        if command == "SEARCH" and odd == "the search":
            raise imaplib.IMAP4.error("UID command error: BAD [b'Unknown search key']")
        return uid(self, command, *args)

    monkeypatch.setattr(imaplib.IMAP4, "uid", refused)
    assert importer.run_import(svc, tmp_path / "b").imported == 1
    assert run_pending(svc) == (1, 0)
    monkeypatch.undo()
    sync(app_client, aid)
    assert len(list((svc.nm.mail_dir / "Alt").glob("*/*"))) == 1


def test_another_server_gets_the_copies_of_both_folders(
    app_client: TestClient, account: dict, tmp_path: Path
) -> None:
    """One had gone up when the account got it: "import again" left it out."""
    aid, me = account["id"], account["email"]
    ctx = app_client.app.state.ctx  # type: ignore[attr-defined]
    for folder in ("Kunden", "Steuer"):
        _file(tmp_path / "b", folder, "1", _mail("bill"))
    assert importer.run_import(ctx.service(aid), tmp_path / "b").imported == 2
    turns = iter([False, True])
    assert run_pending(ctx.service(aid), stop=lambda: next(turns)) == (1, 0)
    other = "b" + me
    seed.connect(HOST, int(PORT or 143), other, PASSWORD).logout()
    server = {"host": HOST, "port": int(PORT or 143), "security": "none", "username": other}
    change = {"imap": server, "password": PASSWORD}
    assert app_client.patch(f"/api/accounts/{aid}", json=change).status_code == 200
    svc = ctx.service(aid)
    _uploaded(app_client, aid, svc)
    assert importer.run_import(svc, tmp_path / "b").imported == 1
    _uploaded(app_client, aid, svc)
    assert _copies(other, ["bill"], ("Kunden", "Steuer")) == [(1, 1)]


def test_a_copy_from_another_server_is_no_proof_that_mail_is_on_this_one(
    app_client: TestClient, account: dict, tmp_path: Path
) -> None:
    """A scanner gives all its mail one Message-ID. On the new server mbsync
    took the first scan that went up for the other, which was here, and the
    upload of that one was left out."""
    aid, me = account["id"], account["email"]
    ctx = app_client.app.state.ctx  # type: ignore[attr-defined]
    contract, invoice = _eml("Contract", "scan@nas"), _eml("Invoice", "scan@nas")
    other = "s" + me
    seed.connect(HOST, int(PORT or 143), other, PASSWORD).logout()
    for user in (me, other):
        conn = imap(user)
        assert conn.create("Scans")[0] == "OK"
        if user == me:
            conn.append("Scans", None, None, contract.replace(b"\n", b"\r\n"))
        conn.logout()
        time.sleep(1.1)  # another UIDVALIDITY
    assert sync(app_client, aid)["state"] == "idle"
    server = {"host": HOST, "port": int(PORT or 143), "security": "none", "username": other}
    change = {"imap": server, "password": PASSWORD}
    assert app_client.patch(f"/api/accounts/{aid}", json=change).status_code == 200
    svc = ctx.service(aid)
    sync(app_client, aid)
    _file(tmp_path / "b", "Scans", "1", invoice)
    _file(tmp_path / "b", "Scans", "2", contract)
    assert importer.run_import(svc, tmp_path / "b").imported == 2
    turns = iter([False, True])
    assert run_pending(svc, stop=lambda: next(turns)) == (1, 0)
    for _ in range(3):
        sync(app_client, aid)
    assert not svc.store.count_pending_ops(aid)
    conn = imap(other)
    assert conn.select("Scans")[1] == [b"2"]
    bodies = [conn.fetch(n, "(BODY[])")[1][0][1] for n in ("1", "2")]
    conn.logout()
    assert sorted(b.split(b"Subject: ")[1].split(b"\r\n")[0] for b in bodies) == [
        b"Contract",
        b"Invoice",
    ]


# --- what the user does meanwhile -------------------------------------------------


@pytest.mark.parametrize("trouble", ["connection lost", "refused once"])
def test_an_undo_beside_an_import_comes_after_what_it_undoes(
    app_client: TestClient,
    account: dict,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    trouble: str,
) -> None:
    """The move to Trash failed for now; Undo came while mbsync ran, went out
    with the uploads, and the next sync moved the message to Trash."""
    aid, me = account["id"], account["email"]
    ctx = app_client.app.state.ctx  # type: ignore[attr-defined]
    svc, worker = ctx.service(aid), ctx.engine.get(aid)
    importer.run_import(svc, _late_backup(tmp_path / "b", ["m0"]))
    move, passes = actions.WriteClient.move, worker._mbsync_passes
    failed, undone = [], []

    def fails_once(self: actions.WriteClient, *args: object) -> str:
        if not failed:
            failed.append(1)
            if trouble == "connection lost":
                raise ConnectionResetError(104, "Connection reset by peer")
            raise actions.ImapError("The server refused to move the message", "protocol")
        return move(self, *args)  # type: ignore[arg-type]

    def undo() -> bool:
        if not undone:
            undone.append(1)
            actions.Actions(svc).apply("inbox", [SEEDED], source="trash", named=[SEEDED])
        return passes()

    monkeypatch.setattr(actions.WriteClient, "move", fails_once)
    monkeypatch.setattr(worker, "_mbsync_passes", undo)
    assert actions.Actions(svc).apply("trash", [SEEDED], source="inbox").done == 1
    _uploaded(app_client, aid, svc)
    sync(app_client, aid)
    assert failed and undone
    assert _where(me, SEEDED) == ["INBOX"]


@pytest.mark.parametrize("mid", ["scan 0042@x.test", "plain@x.test"])
@pytest.mark.parametrize(("first", "then"), [("archive", "inbox"), ("archive", "trash")])
def test_a_second_action_on_a_message_beside_an_import_counts(
    app_client: TestClient,
    account: dict,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mid: str,
    first: str,
    then: str,
) -> None:
    """Mail that only its UID finds: known anew once mbsync has run."""
    aid, me = account["id"], account["email"]
    svc = app_client.app.state.ctx.service(aid)  # type: ignore[attr-defined]
    conn = imap(me)
    conn.append("INBOX", None, None, _eml("scan page", mid))
    conn.logout()
    sync(app_client, aid)
    [found] = svc.nm.search_messages('subject:"scan page"', 0, 5)
    importer.run_import(svc, _late_backup(tmp_path / "b", ["m0", "m1", "m2", "m3"]))
    append, uploads = actions.WriteClient.append, []

    def meanwhile(self: actions.WriteClient, *args: object) -> None:
        append(self, *args)  # type: ignore[arg-type]
        uploads.append(1)
        do = actions.Actions(svc).apply
        if len(uploads) == 1:
            assert do(first, [found], source="inbox").done == 1
        if len(uploads) == 2:
            assert do(then, [found], source=first, named=[found]).done == 1

    monkeypatch.setattr(actions.WriteClient, "append", meanwhile)
    _uploaded(app_client, aid, svc)
    sync(app_client, aid)
    assert _where(me, mid) == ["INBOX" if then == "inbox" else "Trash"]


def test_a_user_who_is_busy_does_not_stop_an_import(
    app_client: TestClient, account: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A change in every mbsync pass: one message goes up a sync, at least."""
    aid = account["id"]
    ctx = app_client.app.state.ctx  # type: ignore[attr-defined]
    svc, worker = ctx.service(aid), ctx.engine.get(aid)
    importer.run_import(svc, _late_backup(tmp_path / "b", ["m0", "m1", "m2"]))
    passes = worker._mbsync_passes

    def busy() -> bool:
        actions.Actions(svc).apply("inbox", [SEEDED], source="archive", named=[SEEDED])
        return passes()

    monkeypatch.setattr(worker, "_mbsync_passes", busy)
    left = []
    for _ in range(3):
        sync(app_client, aid)
        left.append(svc.store.count_pending_ops(aid, imports=True))
    assert left == [2, 1, 0]


def test_a_copy_flagged_as_deleted_is_no_copy(
    app_client: TestClient, account: dict, tmp_path: Path
) -> None:
    """It goes when a mail program empties the folder: many only flag."""
    aid, me = account["id"], account["email"]
    svc = app_client.app.state.ctx.service(aid)  # type: ignore[attr-defined]
    conn = imap(me)
    conn.append("INBOX", None, None, _mail("flagged"))
    sync(app_client, aid)
    [uid] = seed.search(conn, "INBOX", 'HEADER Message-ID "<flagged@late.test>"')
    conn.select("INBOX")
    conn.store(uid, "+FLAGS.SILENT", "\\Deleted")
    conn.unselect()
    sync(app_client, aid)
    report = importer.run_import(svc, _late_backup(tmp_path / "b", ["flagged"]))
    assert (report.imported, report.whole) == (1, True), report.to_dict()
    _uploaded(app_client, aid, svc)
    conn.select("INBOX")
    conn.expunge()
    conn.logout()
    assert _copies(me, ["flagged"], ("INBOX",)) == [(1,)]


def test_a_change_of_ones_own_is_tried_once_a_sync_beside_an_import(
    app_client: TestClient, account: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A server that was busy for three syncs, and the change was given up."""
    aid = account["id"]
    svc = app_client.app.state.ctx.service(aid)  # type: ignore[attr-defined]
    importer.run_import(svc, _late_backup(tmp_path / "b", ["m0"]))

    def refuse(*_: object) -> None:
        raise actions.ImapError("The server refused it: busy", "protocol")

    monkeypatch.setattr(actions.WriteClient, "move", refuse)
    monkeypatch.setattr(actions.WriteClient, "append", refuse)
    move = {"ids": ["seed1@test.invalid"], "sources": ["INBOX"], "dest": "Archive"}
    svc.store.enqueue_op(aid, "move", move)
    for n in range(1, MAX_ATTEMPTS):
        sync(app_client, aid)
        assert [op["attempts"] for op in svc.store.pending_ops(aid, imports=False)] == [n]


def test_a_message_on_its_way_to_the_server_before_goes_to_the_new_one(
    app_client: TestClient, account: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    aid, me = account["id"], account["email"]
    ctx = app_client.app.state.ctx  # type: ignore[attr-defined]
    mids = ["m0", "m1", "m2"]
    importer.run_import(ctx.service(aid), _late_backup(tmp_path / "b", mids))
    append, going, go = actions.WriteClient.append, threading.Event(), threading.Event()

    def slow(self: actions.WriteClient, folder: str, raw: bytes, *rest: object) -> None:
        if b"<m1@" in raw and not going.is_set():
            going.set()
            go.wait(30)
        append(self, folder, raw, *rest)  # type: ignore[arg-type]

    monkeypatch.setattr(actions.WriteClient, "append", slow)
    thread = threading.Thread(target=sync, args=(app_client, aid))
    thread.start()
    assert going.wait(30)
    other = "n" + me
    seed.connect(HOST, int(PORT or 143), other, PASSWORD).logout()
    server = {"host": HOST, "port": int(PORT or 143), "security": "none", "username": other}
    change = {"imap": server, "password": PASSWORD}
    assert app_client.patch(f"/api/accounts/{aid}", json=change).status_code == 200
    go.set()
    thread.join()
    svc = ctx.service(aid)
    _uploaded(app_client, aid, svc)
    assert importer.run_import(svc, tmp_path / "b").whole
    _uploaded(app_client, aid, svc)
    assert _copies(other, mids, ("INBOX",)) == [(1,)] * 3


def test_mail_that_shares_its_id_and_size_is_compared_once(
    app_client: TestClient, account: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The nightly report of a device: every upload read all before it again."""
    aid = account["id"]
    svc = app_client.app.state.ctx.service(aid)  # type: ignore[attr-defined]
    n = 80
    for i in range(n):
        _file(tmp_path / "b", "NAS", f"{i:03}", _mail("nas") + f"disk {i:03}\n".encode())
    assert importer.run_import(svc, tmp_path / "b").imported == n
    commands, uid = [], imaplib.IMAP4.uid

    def counted(self: imaplib.IMAP4, *args: str) -> object:
        commands.append(args)
        return uid(self, *args)

    monkeypatch.setattr(imaplib.IMAP4, "uid", counted)
    assert run_pending(svc) == (n, 0)
    assert len(commands) <= 5 * n
    assert _copies(account["email"], ["nas"], ("NAS",)) == [(n,)]
