"""Importing Tuta exports and Maildir backups, and the local archive they can
go into. The IMAP side (uploads checked on the server) is in
tests/integration/test_import_imap.py."""

from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from metomail import importer, localstore
from metomail.accounts import Account, AccountError, Accounts, Server
from metomail.agents import route_scope
from metomail.maildir import write_notmuch_config
from metomail.mbsync import local_part
from metomail.service import AccountService
from metomail.settings import Settings
from metomail.store import Store
from tests.conftest import sync

needs_notmuch = pytest.mark.skipif(not shutil.which("notmuch"), reason="needs notmuch")

OLD = time.time() - 3600  # files of a finished export


def eml(subject: str, mid: str | None = None, crlf: bool = True, sender: str = "a@x.test") -> bytes:
    head = f"Message-ID: <{mid}>\n" if mid else ""
    text = (
        f"From: {sender}\nTo: me@x.test\nSubject: {subject}\n{head}"
        f"Date: Mon, 1 Jan 2024 10:00:00 +0000\n\n{subject} body\n"
    )
    return (text.replace("\n", "\r\n") if crlf else text).encode()


def put(path: Path, raw: bytes, mtime: float = OLD) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    os.utime(path, (mtime, mtime))
    return path


def tuta_export(root: Path) -> Path:
    """A Tuta export as the Turkish app writes it."""
    base = root / "TutaExport-2026-12-21"
    put(base / "Gelen Kutusu" / "2025-04-21-14h44m37s-OON9Wsq--3-9-Hello.eml", eml("Hello", "h@x"))
    put(base / "Gelen Kutusu" / "2025-04-22-09h00m00s-OOR3qGi--3-9-Second.eml", eml("Two", "2@x"))
    put(base / "Gönderilenler" / "2025-04-23-10h00m00s-OOS--3-9-Sent.eml", eml("Sent", None))
    put(base / "Taslaklar" / "2025-04-24-10h00m00s-OOT--3-9-Draft.eml", eml("Draft", None))
    put(base / "Arşiv" / "2025-01-01-10h00m00s-OOU--7-9-Old.eml", eml("Old", "old@x"))
    put(base / "Spam" / "2025-01-02-10h00m00s-OOV--3-9-Buy.eml", eml("Buy", "buy@x"))
    put(base / "Projeler" / "2025-01-03-10h00m00s-OOW--3-9-Plan.eml", eml("Plan", "plan@x"))
    return root


def maildir(root: Path) -> Path:
    """A Dovecot Maildir++ backup."""
    put(root / "cur" / "1700000000.M1P1.old:2,S", eml("Read", "read@x", crlf=False))
    put(root / "cur" / "1700000001.M1P1.old:2,FS", eml("Starred", "star@x", crlf=False))
    put(root / "cur" / "1700000002.M1P1.old:2,ST", eml("Trashed flag", "t@x", crlf=False))
    put(root / "new" / "1700000003.M1P1.old", eml("Unread", "unread@x", crlf=False))
    (root / "tmp").mkdir()
    put(root / "dovecot-uidlist", b"3 V1 N4\n")
    put(root / ".Sent" / "cur" / "1700000004.M1P1.old:2,S", eml("Mine", "mine@x", crlf=False))
    (root / ".Sent" / "new").mkdir()
    put(root / ".INBOX.Work" / "cur" / "1.M1P1.old:2,RS", eml("Work", "work@x", crlf=False))
    (root / ".INBOX.Work" / "new").mkdir()
    # "Gönderilmiş Öğeler/Eski" in modified UTF-7, the way Dovecot names it.
    old = root / ".G&APY-nderilmi&AV8- &ANY-&AR8-eler.Eski"
    put(old / "cur" / "2.M1P1.old:2,S", eml("Older", "older@x", crlf=False))
    (old / "new").mkdir()
    (root / ".notmuch" / "xapian").mkdir(parents=True)
    return root


def service(tmp_path: Path, local: bool = True) -> AccountService:
    settings = Settings(data_dir=tmp_path / "data")
    settings.ensure_dirs()
    store = Store(settings.db_path)
    accounts = Accounts(store, settings)
    if local:
        account = accounts.create_local("me@x.test", "Me")
    else:
        account = accounts.save(
            Account(
                id="a",
                email="me@x.test",
                imap=Server("imap.x.test", 993, "ssl", "me"),
                roles={"inbox": "INBOX", "sent": "Sent", "drafts": "Drafts"},
            ),
            imap_password="pw",
        )
    write_notmuch_config(account, accounts)
    return AccountService(account, accounts, store)


# --- reading sources ------------------------------------------------------------


def test_a_tuta_export_maps_its_localized_folders_to_roles(tmp_path: Path) -> None:
    root = tuta_export(tmp_path / "tuta")
    assert importer.detect(root) == "tuta"
    source = importer.scan(root)
    assert source.inside == "TutaExport-2026-12-21"
    by_name = {f.name: f for f in source.folders}
    assert set(by_name) == {"inbox", "sent", "drafts", "archive", "spam", "Projeler"}
    assert len(by_name["inbox"].files) == 2
    assert by_name["Projeler"].role is None and by_name["Projeler"].parts == ("Projeler",)
    # Nothing in an export says what was unread: it was all read in Tuta.
    assert {flags for _, flags in by_name["inbox"].files} == {"S"}
    assert {flags for _, flags in by_name["drafts"].files} == {"DS"}


def test_an_older_flat_tuta_export_goes_to_the_inbox(tmp_path: Path) -> None:
    put(tmp_path / "TutaExport-2025-04-21" / "2025-04-21-14h44m37s-a--3-9-x.eml", eml("x", "x@x"))
    source = importer.scan(tmp_path)
    assert [(f.role, len(f.files)) for f in source.folders] == [("inbox", 1)]


def test_several_tuta_exports_side_by_side_read_as_one(tmp_path: Path) -> None:
    put(tmp_path / "TutaExport-2026-10-27" / "Gelen Kutusu" / "a.eml", eml("a", "a@x"))
    put(tmp_path / "TutaExport-2026-12-21" / "Gelen Kutusu" / "b.eml", eml("b", "b@x"))
    put(tmp_path / "TutaExport-2026-12-21" / "Gönderilenler" / "c.eml", eml("c"))
    source = importer.scan(tmp_path)
    assert {f.name: len(f.files) for f in source.folders} == {"inbox": 2, "sent": 1}


def test_an_export_of_only_sent_mail_stays_sent(tmp_path: Path) -> None:
    put(tmp_path / "export" / "Sent" / "a.eml", eml("a"))
    assert [f.role for f in importer.scan(tmp_path / "export").folders] == ["sent"]


def test_a_maildir_backup_keeps_folders_and_flags(tmp_path: Path) -> None:
    maildir(tmp_path / "backup" / "Maildir")
    assert importer.detect(tmp_path / "backup") == "maildir"
    source = importer.scan(tmp_path / "backup")
    by_name = {f.name: f for f in source.folders}
    assert set(by_name) == {"inbox", "sent", "Work", "Gönderilmiş Öğeler/Eski"}
    flags = {p.name.split(".")[0]: f for p, f in by_name["inbox"].files}
    # Unread in new/, starred kept, and "trashed" never imported.
    assert flags == {"1700000000": "S", "1700000001": "FS", "1700000002": "S", "1700000003": ""}
    assert [f for _, f in by_name["Work"].files] == ["RS"]
    # Shown as the folder is named, not as the backup spells it on disk.
    assert by_name["Gönderilmiş Öğeler/Eski"].label == "Gönderilmiş Öğeler/Eski"
    assert source.inside == "Maildir"


def test_a_folder_in_folders_maildir_is_read_too(tmp_path: Path) -> None:
    for folder in ("INBOX", "Sent", "Projects/2024"):
        put(tmp_path / folder / "cur" / f"1.{folder[-4:]}:2,S", eml(folder, f"{folder}@x"))
        (tmp_path / folder / "new").mkdir()
    source = importer.scan(tmp_path)
    assert {f.name for f in source.folders} == {"inbox", "sent", "Projects/2024"}


def test_hostile_folder_names_are_cleaned(tmp_path: Path) -> None:
    for name in ('Say "hi"\\now', "cur", "..hidden"):
        put(tmp_path / "export" / name / "a.eml", eml(name))
    put(tmp_path / "export" / "Inbox" / "x.eml", eml("x"))
    names = {f.name for f in importer.scan(tmp_path / "export").folders}
    assert names == {"inbox", "Say _hi__now", "_cur", "hidden"}


def test_links_are_never_followed(tmp_path: Path) -> None:
    secret = put(tmp_path / "secret" / "passwd.eml", eml("secret", "secret@x"))
    root = tmp_path / "export"
    put(root / "Inbox" / "a.eml", eml("a", "a@x"))
    (root / "Inbox" / "link.eml").symlink_to(secret)
    (root / "Elsewhere").symlink_to(secret.parent)
    files = [p.name for f in importer.scan(root).folders for p, _ in f.files]
    assert files == ["a.eml"]
    with pytest.raises(importer.NotMail):
        importer.read_message(root / "Inbox" / "link.eml")


def test_what_is_not_mail_is_skipped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for i, raw in enumerate((b"\x89PNG\r\n\x1a\n binary", b"", b"Hello: x\n\nno mail")):
        with pytest.raises(importer.NotMail):
            importer.read_message(put(tmp_path / f"{i}.eml", raw))
    # An mbox separator line in front is dropped.
    path = put(tmp_path / "e.eml", b"From a@x Mon Jan 1\n" + eml("e"))
    assert importer.read_message(path).raw.startswith(b"From: ")
    monkeypatch.setattr(importer, "MAX_MESSAGE", 100)
    with pytest.raises(importer.NotMail, match="larger than"):
        importer.read_message(put(tmp_path / "d.eml", eml("x" * 200)))


def test_a_file_still_being_written_waits(tmp_path: Path) -> None:
    path = put(tmp_path / "a.eml", eml("a"), mtime=time.time())
    with pytest.raises(importer.Unsettled):
        importer.read_message(path)


def test_the_same_message_has_one_digest_whatever_its_line_endings() -> None:
    assert importer.digest(eml("x", crlf=True)) == importer.digest(eml("x", crlf=False))
    assert importer.digest(eml("x")) != importer.digest(eml("y"))


def test_arrival_comes_from_tuta_file_names_and_maildir_times(tmp_path: Path) -> None:
    raw = eml("x")
    path = put(tmp_path / "2025-04-21-14h44m37s-OON9Wsq--3-9-x.eml", raw)
    assert time.localtime(importer.arrival(path, importer.read_message(path), "tuta"))[:6] == (
        2025,
        4,
        21,
        14,
        44,
        37,
    )
    other = put(tmp_path / "x.eml", raw)
    assert (
        importer.arrival(other, importer.read_message(other), "tuta") == 1704103200.0
    )  # the Date header
    assert importer.arrival(other, importer.read_message(other), "maildir") == pytest.approx(OLD)


def test_the_web_ui_imports_only_from_inside_the_import_folder(tmp_path: Path) -> None:
    directory = tmp_path / "import"
    (directory / "ok").mkdir(parents=True)
    (tmp_path / "outside").mkdir()
    (directory / "escape").symlink_to(tmp_path / "outside")
    assert importer.resolve_source(directory, "ok") == directory / "ok"
    for name in ("..", "../outside", "ok/..", ".hidden", "escape", "", "a\0b", "missing"):
        with pytest.raises(importer.ImportError_):
            importer.resolve_source(directory, name)


# --- the local archive ------------------------------------------------------------


def test_a_local_archive_has_no_server(tmp_path: Path) -> None:
    svc = service(tmp_path)
    account = svc.account
    assert account.local and account.imap is None and account.smtp is None
    assert account.roles["inbox"] == "INBOX" and account.roles["trash"] == "Trash"
    assert (svc.nm.mail_dir / "Archive" / "cur").is_dir()
    with pytest.raises(AccountError):
        account.server  # noqa: B018
    account.imap = Server("imap.x.test", 993, "ssl", "me")
    with pytest.raises(AccountError):
        account.validate()
    imap_account = Account(id="b", email="b@x.test", imap=None)
    with pytest.raises(AccountError):
        imap_account.validate()


def test_delivery_is_atomic_and_keeps_flags(tmp_path: Path) -> None:
    path = localstore.deliver(tmp_path, "Work/2024", eml("x"), "SFT")
    assert path.parent == tmp_path / "Work" / "2024" / "cur"
    assert path.name.endswith(":2,FS")
    assert path.read_bytes() == eml("x")
    assert not list((tmp_path / "Work" / "2024" / "tmp").iterdir())
    assert oct(path.stat().st_mode & 0o777) == "0o600"


@pytest.mark.parametrize("folder", ["../x", "a/../../x", ".hidden", "INBOX/cur", "", "a//b"])
def test_delivery_refuses_folders_outside_the_mail_dir(tmp_path: Path, folder: str) -> None:
    with pytest.raises(localstore.LocalStoreError):
        localstore.deliver(tmp_path / "mail", folder, eml("x"))


def test_imap_flags_become_maildir_flags() -> None:
    assert localstore.flags_from_imap("(\\Seen \\Draft)") == "DS"
    assert localstore.flags_from_imap("(\\Deleted \\Flagged)") == "F"
    assert localstore.flags_from_imap("()") == ""


def test_user_folders_follow_the_server_naming(tmp_path: Path) -> None:
    account = Account(id="a", email="a@x.test", imap=Server("h", 993, "ssl", "u"))
    account.separator = "."
    account.roles = {"inbox": "INBOX", "sent": "INBOX.Sent"}
    # Courier keeps every folder under INBOX; the separator cannot hide in a name.
    old = f"INBOX/{local_part('Arşiv 2_0')}/Eski"
    assert importer.user_folder(account, ("Arşiv 2.0", "Eski")) == old
    account.roles = {"inbox": "INBOX", "sent": "Sent"}
    assert importer.user_folder(account, ("inbox", "Work")) == "INBOX/Work"


# --- the API ----------------------------------------------------------------------


@pytest.fixture
def import_dir(settings: Settings) -> Path:
    return settings.imports


def test_import_sources_are_listed(app_client: TestClient, import_dir: Path) -> None:
    tuta_export(import_dir / "tuta")
    maildir(import_dir / "old-server")
    (import_dir / "empty").mkdir()
    r = app_client.get("/api/import/sources")
    assert r.status_code == 200, r.text
    found = {s["name"]: (s["kind"], s["messages"]) for s in r.json()["sources"]}
    assert found == {"tuta": ("tuta", 7), "old-server": ("maildir", 7), "empty": (None, 0)}


def test_a_local_archive_is_created_and_refuses_server_settings(app_client: TestClient) -> None:
    r = app_client.post("/api/accounts/local", json={"email": "me@tuta.io", "name": "Me"})
    assert r.status_code == 201, r.text
    acct = r.json()
    assert acct["kind"] == "local" and acct["imap"] is None and acct["provider"] == "local"
    imap = {"host": "imap.x.test", "port": 993, "security": "ssl", "username": "me"}
    r = app_client.patch(f"/api/accounts/{acct['id']}", json={"imap": imap})
    assert r.status_code == 400
    r = app_client.patch(f"/api/accounts/{acct['id']}", json={"password": "x"})
    assert r.status_code == 400
    r = app_client.patch(f"/api/accounts/{acct['id']}", json={"name": "Renamed"})
    assert r.status_code == 200 and r.json()["name"] == "Renamed"
    r = app_client.post("/api/oauth/google/start", json={"account_id": acct["id"]})
    assert r.status_code in (400, 409)


def test_imports_refuse_paths_outside_the_import_folder(
    app_client: TestClient, import_dir: Path, tmp_path: Path
) -> None:
    acct = app_client.post("/api/accounts/local", json={"email": "me@tuta.io"}).json()
    import_dir.mkdir(parents=True, exist_ok=True)
    tuta_export(tmp_path / "elsewhere")
    for source in ("../elsewhere", str(tmp_path / "elsewhere"), "missing"):
        r = app_client.post(f"/api/accounts/{acct['id']}/import", json={"source": source})
        assert r.status_code == 422, (source, r.text)
    assert app_client.get(f"/api/accounts/{acct['id']}/import").json() == {
        "state": "idle",
        "uploading": 0,
        "refused": 0,
        "waiting": "",
    }


def test_agent_tokens_reach_no_import() -> None:
    for method, path in (
        ("GET", "/api/import/sources"),
        ("GET", "/api/accounts/a/import"),
        ("POST", "/api/accounts/a/import"),
        ("DELETE", "/api/accounts/a/import"),
        ("POST", "/api/accounts/local"),
    ):
        assert route_scope(method, path) is None, path


# --- importing (needs notmuch) ----------------------------------------------------


def _tags(svc: AccountService, query: str) -> int:
    return svc.nm.count(query, include_excluded=True)


@needs_notmuch
def test_a_tuta_export_lands_in_a_local_archive_once(tmp_path: Path) -> None:
    svc = service(tmp_path)
    root = tuta_export(tmp_path / "tuta")
    report = importer.run_import(svc, root)
    assert report.state == "done", report.to_dict()
    assert (report.imported, report.duplicates, report.skipped) == (7, 0, 0)
    assert report.folders == {
        "INBOX": 2,
        "Sent": 1,
        "Drafts": 1,
        "Archive": 1,
        "Spam": 1,
        "Projeler": 1,
    }
    assert _tags(svc, "tag:inbox") == 2
    assert _tags(svc, "tag:sent") == 1
    assert _tags(svc, "tag:draft") == 1
    assert _tags(svc, "tag:archive") == 1
    assert _tags(svc, "tag:spam") == 1
    assert _tags(svc, 'folder:"Projeler"') == 1
    assert _tags(svc, "tag:unread") == 0
    assert _tags(svc, "tag:new") == 0
    # The source is only read.
    assert len(list((root / "TutaExport-2026-12-21" / "Gelen Kutusu").iterdir())) == 2

    again = importer.run_import(svc, root)
    assert (again.imported, again.duplicates) == (0, 7)
    assert _tags(svc, "*") == 7


@needs_notmuch
def test_a_maildir_backup_keeps_read_and_starred_state(tmp_path: Path) -> None:
    svc = service(tmp_path)
    report = importer.run_import(svc, maildir(tmp_path / "backup"))
    assert report.imported == 7, report.to_dict()
    assert _tags(svc, "tag:unread") == 1
    assert _tags(svc, "tag:unread and subject:Unread") == 1
    assert _tags(svc, "tag:flagged and subject:Starred") == 1
    assert _tags(svc, "tag:replied and subject:Work") == 1
    assert _tags(svc, "tag:sent") == 1
    assert _tags(svc, 'folder:"Gönderilmiş Öğeler/Eski"') == 1
    names = [p.name for p in (svc.nm.mail_dir / "INBOX" / "cur").iterdir()]
    assert not [n for n in names if "T" in n.split(":2,")[1]]


@needs_notmuch
def test_mail_sent_to_yourself_keeps_both_copies(tmp_path: Path) -> None:
    svc = service(tmp_path)
    root = tmp_path / "export"
    put(root / "Inbox" / "a.eml", eml("Note to self", "self@x", sender="me@x.test"))
    sent = eml("Note to self", "self@x", sender="me@x.test").replace(
        b"Subject", b"X-Sent: 1\r\nSubject"
    )
    put(root / "Sent" / "a.eml", sent)
    report = importer.run_import(svc, root)
    assert report.imported == 2 and report.duplicates == 0
    assert len(svc.nm.search_files('id:"self@x"')) == 2


@needs_notmuch
def test_two_deliveries_of_one_message_are_both_kept(tmp_path: Path) -> None:
    """Directly and through a mailing list: one Message-ID, two different
    files in the mailbox they came from (seen in a real Tuta export)."""
    svc = service(tmp_path)
    root = tmp_path / "export"
    direct = eml("Meeting", "meeting@x")
    via_list = direct.replace(b"Subject:", b"List-Id: <team.x>\r\nSubject:") + b"-- \r\nfooter\r\n"
    put(root / "Inbox" / "a.eml", direct)
    put(root / "Inbox" / "b.eml", via_list)
    report = importer.run_import(svc, root)
    assert (report.imported, report.duplicates) == (2, 0)
    assert len(svc.nm.search_files('id:"meeting@x"')) == 2
    assert importer.run_import(svc, root).imported == 0


@needs_notmuch
def test_mail_deleted_after_an_import_stays_deleted(tmp_path: Path) -> None:
    svc = service(tmp_path)
    root = tmp_path / "export"
    put(root / "Inbox" / "a.eml", eml("Gone", "gone@x"))
    assert importer.run_import(svc, root).imported == 1
    for name in svc.nm.search_files('id:"gone@x"'):
        os.unlink(name)
    svc.nm.new()
    assert importer.run_import(svc, root).imported == 0
    assert _tags(svc, 'id:"gone@x"') == 0


@needs_notmuch
def test_into_an_imap_account_messages_are_queued_for_the_server(tmp_path: Path) -> None:
    svc = service(tmp_path, local=False)
    report = importer.run_import(svc, tuta_export(tmp_path / "tuta"))
    assert report.queued and report.imported == 7
    ops = svc.store.pending_ops("a")
    dests = sorted(op["payload"]["dest"] for op in ops)
    assert dests == ["Archive", "Drafts", "INBOX", "INBOX", "Junk", "Projeler", "Sent"]
    draft = next(op for op in ops if op["payload"]["dest"] == "Drafts")["payload"]
    assert draft["flags"] == "(\\Draft \\Seen)"
    assert draft["date"] == time.mktime((2025, 4, 24, 10, 0, 0, 0, 0, -1))
    spam = next(op for op in ops if op["payload"]["dest"] == "Junk")["payload"]
    assert spam["record_role"] == "spam"
    # Nothing written locally: mbsync brings it down once the server has it.
    assert not list((svc.nm.mail_dir).glob("*/cur/*"))
    assert importer.run_import(svc, tuta_export(tmp_path / "tuta")).imported == 0


@needs_notmuch
def test_a_local_archive_moves_and_deletes_its_own_files(app_client: TestClient) -> None:
    ctx = app_client.app.state.ctx  # type: ignore[attr-defined]
    acct = app_client.post("/api/accounts/local", json={"email": "me@tuta.io"}).json()
    aid = acct["id"]
    svc = ctx.service(aid)
    root = ctx.settings.imports / "tuta"
    tuta_export(root)
    r = app_client.post(f"/api/accounts/{aid}/import", json={"source": "tuta"})
    assert r.status_code == 202, r.text
    ctx.imports.get(aid).thread.join(60)
    status = app_client.get(f"/api/accounts/{aid}/import").json()
    assert status["state"] == "done" and status["imported"] == 7, status
    mail = svc.nm.mail_dir

    def act(action: str, mid: str, source: str | None = None) -> dict:
        body = {"action": action, "message_ids": [mid], "source": source}
        r = app_client.post(f"/api/accounts/{aid}/actions", json=body)
        assert r.status_code == 200, r.text
        return r.json()

    assert act("archive", "h@x", "inbox")["messages"] == 1
    assert sync(app_client, aid)["state"] == "idle"
    assert len(list((mail / "Archive" / "cur").iterdir())) == 2
    assert _tags(svc, 'id:"h@x" and tag:archive and not tag:inbox') == 1

    # Trash and its undo in one batch: the undo finds it where the trash put it.
    act("trash", "2@x", "inbox")
    act("inbox", "2@x", "trash")
    assert sync(app_client, aid)["state"] == "idle"
    assert _tags(svc, 'id:"2@x" and folder:INBOX and tag:inbox') == 1
    assert not list((mail / "Trash" / "cur").iterdir())

    act("trash", "buy@x", "spam")
    sync(app_client, aid)
    act("delete_forever", "buy@x", "trash")
    assert sync(app_client, aid)["state"] == "idle"
    assert _tags(svc, 'id:"buy@x"') == 0
    assert svc.store.count_pending_ops(aid) == 0

    r = app_client.post(
        f"/api/accounts/{aid}/drafts", json={"to": ["x@y.test"], "subject": "Kept here"}
    )
    assert r.status_code == 201, r.text
    sync(app_client, aid)
    assert _tags(svc, "tag:draft and subject:Kept") == 1


@needs_notmuch
def test_removing_a_local_archive_stops_its_import(app_client: TestClient) -> None:
    ctx = app_client.app.state.ctx  # type: ignore[attr-defined]
    aid = app_client.post("/api/accounts/local", json={"email": "me@tuta.io"}).json()["id"]
    tuta_export(ctx.settings.imports / "tuta")
    assert (
        app_client.post(f"/api/accounts/{aid}/import", json={"source": "tuta"}).status_code == 202
    )
    r = app_client.delete(f"/api/accounts/{aid}", params={"delete_mail": True})
    assert r.status_code == 200, r.text
    assert ctx.imports.get(aid) is None
    assert not ctx.accounts.mail_dir(aid).exists()
    assert ctx.store.imported(aid, ["x"]) == {}


# --- from review --------------------------------------------------------------


def test_odd_times_are_no_arrival(tmp_path: Path) -> None:
    raw = eml("x").replace(b"Mon, 1 Jan 2024", b"Mon, 1 Jan 1900")
    odd = put(tmp_path / "0001-01-01-00h00m00s-a.eml", raw)
    assert importer.arrival(odd, importer.read_message(odd), "tuta") is None
    future = put(tmp_path / "x.eml", raw, mtime=time.time() + 10 * 86400)
    # A file from the future is not "still being written" forever.
    assert importer.arrival(future, importer.read_message(future), "maildir") is None


def test_turkish_dotted_capital_i_matches() -> None:
    assert importer.role_for("İSTENMEYEN") == "spam"
    assert importer.role_for("Gelen Kutusu") == "inbox"


def test_a_batch_of_large_messages_stays_small(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for i in range(5):
        put(tmp_path / "export" / "Inbox" / f"{i}.eml", eml(f"m{i}", f"m{i}@x") + b"x" * 1000)
    source = importer.scan(tmp_path / "export")
    monkeypatch.setattr(importer, "CHUNK_BYTES", 2000)
    imp = importer.Importer(service(tmp_path), source)
    sizes = [len(b) for b in imp._batches(0, range(5))]
    assert sizes == [2, 2, 1]


def refuse(svc: AccountService, error: str = "[CANNOT] name too long") -> None:
    """Have the server refuse every waiting message for good."""
    from metomail import actions

    for op in svc.store.pending_ops("a"):
        actions._fail(svc.store, svc, {**op, "attempts": actions.MAX_ATTEMPTS - 1}, error)


@needs_notmuch
def test_a_refused_upload_is_kept_as_it_was_and_can_be_imported_again(tmp_path: Path) -> None:
    svc = service(tmp_path, local=False)
    root = tmp_path / "old"
    for folder in ("INBOX", "Sent", "Work/2024"):
        put(root / folder / "cur" / "1700000000.M1P1.old:2,F", eml(folder, f"{folder}@x"))
        (root / folder / "new").mkdir()
    for _ in range(2):  # imported again, and refused again
        assert importer.run_import(svc, root).imported == 3
        refuse(svc)
    kept = svc.accounts.unfiled("a")
    assert len(kept) == 3 and {round(p.stat().st_mtime) for p in kept} == {round(OLD)}
    # The kept files are a backup like any other: folders and flags are there.
    again = importer.scan(svc.accounts.dir("a") / "outbox" / "failed")
    assert {f.name: [flags for _, flags in f.files] for f in again.folders} == {
        "inbox": ["F"],
        "sent": ["F"],
        "Work/2024": ["F"],
    }


@needs_notmuch
def test_self_sent_copies_are_kept_on_a_server_without_sent(tmp_path: Path) -> None:
    svc = service(tmp_path, local=False)
    svc.account.roles = {"inbox": "INBOX"}
    localstore.deliver(svc.nm.mail_dir, "INBOX", eml("Note", "note@x", sender="me@x.test"))
    svc.nm.new()
    put(tmp_path / "export" / "Sent" / "a.eml", eml("Note", "note@x", sender="me@x.test"))
    report = importer.run_import(svc, tmp_path / "export")
    assert (report.imported, report.duplicates) == (1, 0), report.to_dict()
    assert svc.store.pending_ops("a")[0]["payload"]["dest"] == "Sent"


# --- names ----------------------------------------------------------------------

LATIN1 = os.fsdecode(b"G\xf6nderilenler")


def _bytes_named(path: Path) -> Path:
    try:
        path.mkdir(parents=True)
    except OSError:
        pytest.skip("this file system takes only UTF-8 names")
    return path


@needs_notmuch
def test_names_that_are_not_utf8_are_listed_and_imported(
    app_client: TestClient, import_dir: Path
) -> None:
    folder = _bytes_named(import_dir / LATIN1 / LATIN1)
    put(folder / "a.eml", eml("a", "a@x"))
    put(folder / (LATIN1 + ".eml"), b"no mail")
    put(import_dir / LATIN1 / "Inbox" / "b.eml", eml("b", "b@x"))
    r = app_client.get("/api/import/sources")
    assert r.status_code == 200, r.text
    [source] = r.json()["sources"]
    assert source["name"].startswith("G\ufffdnderilenler (") and source["messages"] == 3
    aid = app_client.post("/api/accounts/local", json={"email": "me@tuta.io"}).json()["id"]
    r = app_client.post(f"/api/accounts/{aid}/import", json={"source": source["name"]})
    assert r.status_code == 202, r.text
    app_client.app.state.ctx.imports.get(aid).thread.join(60)  # type: ignore[attr-defined]
    r = app_client.get(f"/api/accounts/{aid}/import")
    assert r.status_code == 200, r.text
    assert (r.json()["state"], r.json()["imported"], r.json()["skipped"]) == ("done", 2, 1)


@needs_notmuch
def test_one_folder_that_cannot_be_stored_does_not_stop_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for folder in ("Aaa", "Bad", "Bad2", "Zzz"):
        put(tmp_path / "e" / folder / "a.eml", eml(folder, f"{folder}@x"))
        put(tmp_path / "e" / folder / "b.eml", eml(folder + "2", f"{folder}2@x"))
    svc = service(tmp_path)
    deliver, destination = importer.deliver, importer.destination

    def refusing(mail_dir: Path, folder: str, *rest: Any) -> Path:
        if folder == "Bad":
            raise OSError(36, "File name too long")
        return deliver(mail_dir, folder, *rest)

    def nowhere(svc, folder):  # type: ignore[no-untyped-def]
        if folder.name == "Bad2":
            raise UnicodeEncodeError("utf-8", "x", 0, 1, "surrogates not allowed")
        return destination(svc, folder)

    monkeypatch.setattr(importer, "deliver", refusing)
    monkeypatch.setattr(importer, "destination", nowhere)
    report = importer.run_import(svc, tmp_path / "e")
    assert (report.state, report.imported, report.failed, report.done) == ("done", 4, 4, 8)
    assert [e.split(":")[0] for e in report.errors] == ["Folder Bad", "Folder Bad2"]
    # Nothing of it was remembered as imported: it goes in once it can.
    monkeypatch.undo()
    assert importer.run_import(svc, tmp_path / "e").imported == 4


@needs_notmuch
def test_a_full_disk_ends_the_import(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import errno

    put(tmp_path / "e" / "Inbox" / "a.eml", eml("a", "a@x"))

    def full(*a: object, **kw: object) -> Path:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(importer, "deliver", full)
    report = importer.run_import(service(tmp_path), tmp_path / "e")
    assert report.state == "error" and "No space left" in report.error


# --- copies ---------------------------------------------------------------------


@needs_notmuch
def test_a_message_filed_in_two_folders_is_kept_in_both(tmp_path: Path) -> None:
    root = tmp_path / "Maildir"
    for folder in ("", ".Taxes"):
        put(root / folder / "cur" / "1700000000.M1P1.old:2,S", eml("Bill", "bill@x"))
        put(root / folder / "cur" / "1700000001.M1P1.old:2,S", eml("No id", None))
        (root / folder / "new").mkdir()
    svc = service(tmp_path)
    report = importer.run_import(svc, tmp_path / "Maildir")
    assert (report.imported, report.folders) == (4, {"INBOX": 2, "Taxes": 2}), report.to_dict()
    assert importer.run_import(svc, tmp_path / "Maildir").imported == 0


@needs_notmuch
def test_an_import_cut_short_between_two_copies_brings_the_second_later(tmp_path: Path) -> None:
    root, raw = tmp_path / "Maildir", eml("Bill", "bill@x")
    put(root / "cur" / "1700000000.M1P1.old:2,S", raw)
    svc = service(tmp_path)
    assert importer.run_import(svc, tmp_path / "Maildir").imported == 1
    put(root / ".Taxes" / "cur" / "1700000000.M1P1.old:2,S", raw)
    (root / ".Taxes" / "new").mkdir()
    report = importer.run_import(svc, tmp_path / "Maildir")
    assert (report.imported, report.folders) == (1, {"Taxes": 1}), report.to_dict()


@needs_notmuch
def test_mail_moved_in_tuta_since_the_last_export_is_not_imported_twice(tmp_path: Path) -> None:
    svc = service(tmp_path)
    put(tmp_path / "one" / "Inbox" / "a.eml", eml("Moved", None))
    assert importer.run_import(svc, tmp_path / "one").imported == 1
    put(tmp_path / "two" / "Kunden" / "a.eml", eml("Moved", None))
    report = importer.run_import(svc, tmp_path / "two")
    assert (report.imported, report.duplicates) == (0, 1)


@needs_notmuch
def test_both_deliveries_of_a_message_move_and_go_together(app_client: TestClient) -> None:
    ctx = app_client.app.state.ctx  # type: ignore[attr-defined]
    aid = app_client.post("/api/accounts/local", json={"email": "me@tuta.io"}).json()["id"]
    direct = eml("List mail", "twice@x")
    svc = ctx.service(aid)
    localstore.deliver(svc.nm.mail_dir, "INBOX", direct)
    localstore.deliver(
        svc.nm.mail_dir, "INBOX", direct.replace(b"Subject:", b"List-Id: <l.x>\r\nSubject:")
    )
    sync(app_client, aid)

    def files(folder: str) -> int:
        return len(list((svc.nm.mail_dir / folder / "cur").glob("*")))

    def act(action: str, source: str) -> None:
        body = {"action": action, "message_ids": ["twice@x"], "source": source}
        r = app_client.post(f"/api/accounts/{aid}/actions", json=body)
        assert r.status_code == 200, r.text
        assert sync(app_client, aid)["state"] == "idle"

    assert files("INBOX") == 2
    act("archive", "inbox")
    assert (files("INBOX"), files("Archive")) == (0, 2)
    assert svc.nm.count("tag:inbox") == 0
    act("inbox", "archive")
    assert (files("INBOX"), files("Archive")) == (2, 0)
    act("trash", "inbox")
    act("delete_forever", "trash")
    assert files("Trash") == 0 and svc.nm.count("*", include_excluded=True) == 0


# --- uploads --------------------------------------------------------------------


@needs_notmuch
def test_removing_an_account_keeps_what_its_server_never_took(tmp_path: Path) -> None:
    from metomail import actions

    svc = service(tmp_path, local=False)
    put(tmp_path / "e" / "Work" / "a.eml", eml("Refused", "r@x"))
    importer.run_import(svc, tmp_path / "e")
    refuse(svc)
    put(tmp_path / "e" / "Inbox" / "b.eml", eml("Waiting", "w@x"))
    svc.store.forget_imports("a")
    importer.run_import(svc, tmp_path / "e")
    actions.Actions(svc).queue_file("Sent", eml("Sent copy", "s@x"))
    kept = svc.accounts.delete(svc.account, delete_mail=True)
    assert kept is not None and kept.parent == tmp_path / "data" / "unfiled"
    assert kept.parent.stat().st_mode & 0o077 == 0
    assert not svc.accounts.dir("a").exists()
    # The kept messages can be imported like any backup.
    folders = {f.name: len(f.files) for f in importer.scan(kept).folders}
    assert folders == {"Work": 1, "inbox": 1, "sent": 1}


def test_removing_an_account_with_nothing_waiting_leaves_nothing(tmp_path: Path) -> None:
    svc = service(tmp_path, local=False)
    assert svc.accounts.delete(svc.account, delete_mail=True) is None
    assert not list((tmp_path / "data").glob("unfiled/*"))


def test_mail_left_by_an_account_removed_in_a_hurry_is_kept_at_the_next_start(
    tmp_path: Path,
) -> None:
    from metomail import actions
    from metomail.context import AppContext

    svc = service(tmp_path, local=False)
    actions.Actions(svc).queue_file("Sent", eml("Sent copy", "s@x"))
    svc.store.execute("DELETE FROM accounts")  # the process died there
    ctx = AppContext(svc.accounts.settings, start_sync=False)
    ctx.start()
    [kept] = (tmp_path / "data" / "unfiled").iterdir()
    assert importer.scan(kept).messages == 1
    ctx.stop()


def test_an_outbox_that_cannot_be_moved_stays_until_it_can(tmp_path: Path) -> None:
    from metomail import actions
    from metomail.context import AppContext

    svc = service(tmp_path, local=False)
    actions.Actions(svc).queue_file("Sent", eml("Sent copy", "s@x"))
    (tmp_path / "data" / "unfiled").write_text("in the way")
    with pytest.raises(OSError):
        svc.accounts.delete(svc.account)
    assert len(list((svc.accounts.dir("a") / "outbox").glob("*.eml"))) == 1
    (tmp_path / "data" / "unfiled").unlink()
    ctx = AppContext(svc.accounts.settings, start_sync=False)
    ctx.start()
    [kept] = (tmp_path / "data" / "unfiled").iterdir()
    assert [f.name for f in importer.scan(kept).folders] == ["sent"]  # it still knows where
    ctx.stop()


@needs_notmuch
def test_an_account_added_again_takes_what_never_went_up(tmp_path: Path) -> None:
    svc = service(tmp_path, local=False)
    for name in ("a", "b"):
        put(tmp_path / "e" / "Inbox" / f"{name}.eml", eml(name, f"{name}@x"))
    assert importer.run_import(svc, tmp_path / "e").imported == 2
    svc.store.finish_op(svc.store.pending_ops("a")[0]["id"])  # one was uploaded
    kept = svc.accounts.delete(svc.account)  # its mail is kept
    assert kept is not None
    again = service(tmp_path, local=False)
    assert importer.run_import(again, tmp_path / "e").imported == 1
    # With the mail gone, nothing of it is remembered, however it went.
    again.accounts.delete(again.account)
    shutil.rmtree(again.nm.mail_dir)
    assert importer.run_import(service(tmp_path, local=False), tmp_path / "e").imported == 2


def test_messages_refused_by_an_older_version_can_be_imported(tmp_path: Path) -> None:
    from metomail.context import AppContext

    svc = service(tmp_path, local=False)
    put(svc.accounts.dir("a") / "outbox" / "failed" / "0a1b.eml", eml("Old copy", "old@x"))
    ctx = AppContext(svc.accounts.settings, start_sync=False)
    ctx.start()
    [folder] = importer.scan(svc.accounts.dir("a") / "outbox" / "failed").folders
    assert (folder.name, len(folder.files)) == ("sent", 1)
    ctx.stop()


# --- "already there" --------------------------------------------------------------


def report_of(svc: AccountService, root: Path) -> tuple[int, int]:
    report = importer.run_import(svc, root)
    assert report.state == "done", report.to_dict()
    return report.imported, report.duplicates


@needs_notmuch
def test_different_mail_with_a_known_message_id_is_imported(tmp_path: Path) -> None:
    """A device that reuses one, a file that was cut short, a forged one in
    Spam, a draft and the mail it became."""
    svc = service(tmp_path)
    mail = svc.nm.mail_dir
    localstore.deliver(mail, "INBOX", eml("NAS report Monday", "nas@x"))
    localstore.deliver(mail, "INBOX", eml("Whole", "cut@x")[:-6])
    localstore.deliver(mail, "Spam", eml("Win now", "contract@x"))
    localstore.deliver(mail, "Drafts", eml("Hello", "draft@x"))
    localstore.deliver(mail, "INBOX", eml("Here", "here@x"))
    svc.nm.new()
    e = tmp_path / "e"
    put(e / "Inbox" / "1.eml", eml("NAS report Friday", "nas@x"))
    put(e / "Inbox" / "2.eml", eml("Whole", "cut@x"))
    put(e / "Inbox" / "3.eml", eml("Signed contract", "contract@x"))
    put(e / "Sent" / "4.eml", eml("Hello", "draft@x"))
    # The same mail, with the line its own server added: left out.
    put(e / "Inbox" / "5.eml", b"X-Server: other\r\n" + eml("Here", "here@x"))
    assert report_of(svc, e) == (4, 1)
    assert report_of(svc, e) == (0, 5)


@needs_notmuch
def test_mail_only_in_the_trash_is_restored(tmp_path: Path) -> None:
    svc = service(tmp_path)
    localstore.deliver(svc.nm.mail_dir, "Trash", eml("Oops", "oops@x"))
    svc.nm.new()
    put(tmp_path / "e" / "Inbox" / "a.eml", eml("Oops", "oops@x"))
    put(tmp_path / "e" / "Trash" / "a.eml", eml("Oops", "oops@x"))
    report = importer.run_import(svc, tmp_path / "e")
    assert (report.folders, report.duplicates) == ({"INBOX": 1}, 1)


@needs_notmuch
def test_mail_the_account_had_stays_deleted_after_an_import(tmp_path: Path) -> None:
    svc = service(tmp_path)
    path = localstore.deliver(svc.nm.mail_dir, "INBOX", eml("Old", "old@x"))
    svc.nm.new()
    put(tmp_path / "e" / "Inbox" / "a.eml", eml("Old", "old@x"))
    assert report_of(svc, tmp_path / "e") == (0, 1)
    path.unlink()
    svc.nm.new()
    assert report_of(svc, tmp_path / "e") == (0, 1)


@needs_notmuch
@pytest.mark.parametrize("first", ["Aaa", "Zzz"])
def test_a_copy_that_failed_is_brought_by_the_next_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first: str
) -> None:
    """Whatever the order of the folders, also for a second delivery."""
    svc = service(tmp_path)
    bill, via_list = eml("Bill", "bill@x"), b"List-Id: <l.x>\r\n" + eml("List", "list@x")
    for folder in ("Aaa", "Zzz"):
        put(tmp_path / "e" / folder / "a.eml", bill)
    put(tmp_path / "e" / first / "b.eml", eml("List", "list@x"))
    put(tmp_path / "e" / ("Zzz" if first == "Aaa" else "Aaa") / "b.eml", via_list)
    deliver = importer.deliver

    def refusing(mail_dir: Path, folder: str, *rest: Any) -> Path:
        if folder == first:
            raise OSError(36, "File name too long")
        return deliver(mail_dir, folder, *rest)

    monkeypatch.setattr(importer, "deliver", refusing)
    report = importer.run_import(svc, tmp_path / "e")
    assert (report.imported, report.failed, report.whole) == (2, 2, False)
    monkeypatch.undo()
    assert report_of(svc, tmp_path / "e") == (2, 2)
    assert report_of(svc, tmp_path / "e") == (0, 4)


@needs_notmuch
def test_a_fuller_export_brings_the_copies_a_smaller_one_lacked(tmp_path: Path) -> None:
    svc = service(tmp_path)
    put(tmp_path / "e" / "Inbox" / "a.eml", eml("Bill", "bill@x"))
    assert report_of(svc, tmp_path / "e") == (1, 0)
    put(tmp_path / "e" / "Bills" / "a.eml", eml("Bill", "bill@x"))
    put(tmp_path / "e" / "Announcements" / "a.eml", b"List-Id: <l>\r\n" + eml("Bill", "bill@x"))
    # The same file twice in one folder is one message.
    put(tmp_path / "e" / "Bills" / "again.eml", eml("Bill", "bill@x"))
    assert report_of(svc, tmp_path / "e") == (2, 2)


@needs_notmuch
def test_a_second_source_while_the_first_uploads_adds_nothing(tmp_path: Path) -> None:
    svc = service(tmp_path, local=False)
    put(tmp_path / "a" / "Inbox" / "a.eml", eml("Same", "same@x"))
    put(tmp_path / "b" / "Inbox" / "a.eml", b"X-Export: 2\r\n" + eml("Same", "same@x"))
    assert report_of(svc, tmp_path / "a") == (1, 0)
    assert report_of(svc, tmp_path / "b") == (0, 1)


@needs_notmuch
@pytest.mark.parametrize("mbox", [b"", b"From a@x Thu Jan  1 00:00:00 2004\n"])
@pytest.mark.parametrize("stray", [b"", b"\n", b"\nthe end\r"])
def test_mail_whose_lines_end_in_cr_alone_is_told_apart(
    tmp_path: Path, stray: bytes, mbox: bytes
) -> None:
    """As old Mac programs saved it. Without one header to read, two of them
    looked the same, and the second was called there already; also with one
    LF somewhere, from a newer program."""
    svc = service(tmp_path)
    for i in (1, 2):
        raw = b"Return-Path: <a@x>\n" + eml(f"m{i}", f"m{i}@x", crlf=False)
        put(tmp_path / f"e{i}" / "Work" / f"{i}.eml", mbox + raw.replace(b"\n", b"\r") + stray)
        report = importer.run_import(svc, tmp_path / f"e{i}")
        assert (report.imported, report.duplicates, report.whole) == (1, 0, True)
    assert svc.nm.count("id:m1@x or id:m2@x") == 2


def test_a_cr_inside_the_first_line_is_left_as_it_is(tmp_path: Path) -> None:
    raw = b"Subject: one\rtwo\r\n" + eml("x", "a@x")
    put(tmp_path / "a.eml", raw)
    assert importer.read_message(tmp_path / "a.eml", tmp_path).raw == raw


def test_an_import_killed_before_it_remembered_does_not_store_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = service(tmp_path)
    put(tmp_path / "e" / "Inbox" / "a.eml", eml("No id", None))

    def killed(*a: Any) -> None:
        raise SystemExit

    monkeypatch.setattr(svc.store, "mark_imported", killed)
    monkeypatch.setattr(importer.Importer, "_finish", lambda self: None)
    with pytest.raises(SystemExit):
        importer.run_import(svc, tmp_path / "e")
    monkeypatch.undo()
    importer.run_import(svc, tmp_path / "e")
    assert len(list((svc.nm.mail_dir / "INBOX" / "cur").iterdir())) == 1


# --- running it -------------------------------------------------------------------


@needs_notmuch
def test_one_import_at_a_time_across_processes(app_client: TestClient, import_dir: Path) -> None:
    put(import_dir / "tuta" / "Inbox" / "a.eml", eml("a", "a@x"))
    ctx = app_client.app.state.ctx  # type: ignore[attr-defined]
    aid = app_client.post("/api/accounts/local", json={"email": "me@tuta.io"}).json()["id"]
    svc = ctx.service(aid)
    other = importer.Importer(svc, importer.scan(import_dir / "tuta"))  # as the command line has
    other.acquire()
    other._save()
    url = f"/api/accounts/{aid}/import"
    assert app_client.get(url).json()["state"] == "running"
    r = app_client.post(url, json={"source": "tuta"})
    assert r.status_code == 409 and "already running" in r.json()["detail"]
    assert app_client.delete(f"/api/accounts/{aid}").status_code == 409
    other._release()  # it was killed
    assert app_client.get(url).json()["state"] == "interrupted"
    assert app_client.post(url, json={"source": "tuta"}).status_code == 202
    ctx.imports.get(aid).thread.join(60)
    # The result is kept: also for the next start of the server.
    ctx.imports.forget(aid)
    assert app_client.get(url).json() | {"state": "done", "imported": 1, "whole": True} == (
        app_client.get(url).json()
    )


@needs_notmuch
def test_no_import_before_the_first_download_is_over(tmp_path: Path) -> None:
    from metomail import mbsync

    svc = service(tmp_path, local=False)
    mail = svc.nm.mail_dir
    with pytest.raises(importer.ImportError_, match="first download"):
        importer.check_ready(svc)
    put(mail / "INBOX" / ".mbsyncstate", b"")
    importer.check_ready(svc)
    (mail / mbsync.DOWNLOADING).write_text("1")
    with pytest.raises(importer.ImportError_):
        importer.check_ready(svc)
    (mail / mbsync.DOWNLOADING).write_text(str(mbsync.OVER))
    importer.check_ready(svc)
    (mail / "INBOX" / ".mbsyncstate").unlink()  # "over" after failures alone
    with pytest.raises(importer.ImportError_):
        importer.check_ready(svc)
    put(mail / "INBOX" / ".mbsyncstate", b"")
    importer.check_ready(service(tmp_path / "local"))


@needs_notmuch
def test_a_file_that_settles_during_the_import_goes_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(importer, "SETTLE_SECONDS", 0.3)
    put(tmp_path / "e" / "Inbox" / "a.eml", eml("a", "a@x"), mtime=time.time())
    put(tmp_path / "e" / "Inbox" / "b.eml", eml("b", "b@x"), mtime=time.time() + 0.8)
    report = importer.run_import(service(tmp_path), tmp_path / "e")
    assert report.imported + report.unsettled == 2 and report.imported >= 1
    assert report.whole == (report.unsettled == 0)


@needs_notmuch
def test_the_reason_for_a_failure_is_not_lost_among_skipped_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for i in range(60):
        put(tmp_path / "e" / "Aaa" / f"{i}.eml", b"no mail")
    put(tmp_path / "e" / "Bad" / "a.eml", eml("a", "a@x"))

    def refusing(*a: Any) -> Path:
        raise OSError(36, "File name too long")

    monkeypatch.setattr(importer, "deliver", refusing)
    report = importer.run_import(service(tmp_path), tmp_path / "e")
    assert report.skipped == 60 and len(report.errors) == importer.MAX_SKIPPED + 2
    assert any("Folder Bad: " in e and "too long" in e for e in report.errors)
    assert report.errors[-1] == "…and 50 more files skipped"


@needs_notmuch
def test_failing_to_index_is_an_error_not_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from metomail.notmuch import NotmuchError

    put(tmp_path / "e" / "Inbox" / "a.eml", eml("a", "a@x"))

    def broken(self: importer.Importer) -> None:
        raise NotmuchError("database locked")

    monkeypatch.setattr(importer.Importer, "_index", broken)
    report = importer.run_import(service(tmp_path), tmp_path / "e")
    assert report.state == "error" and "database locked" in report.error


@needs_notmuch
def test_a_folder_swapped_for_a_link_is_not_followed(tmp_path: Path) -> None:
    root = tmp_path / "import" / "src"
    put(root / "cur" / "1700000000.M1P1.x:2,S", eml("inside", "in@x"))
    put(tmp_path / "outside" / "1700000000.M1P1.x:2,S", eml("OUTSIDE", "out@x"))
    source = importer.scan(root)
    shutil.rmtree(root / "cur")
    (root / "cur").symlink_to(tmp_path / "outside")
    report = importer.Importer(service(tmp_path), source).run()
    assert (report.imported, report.skipped) == (0, 1)


# --- accounts that follow each other ------------------------------------------------


def test_an_account_never_takes_over_the_mail_of_another_kind(tmp_path: Path) -> None:
    svc = service(tmp_path)
    accounts, first = svc.accounts, svc.account.id
    svc.store.mark_imported(first, "sha256:1", "inbox", "c", None)
    accounts.delete(svc.account)  # and keep its mail
    assert accounts.new_id("me@x.test") != first  # an IMAP account would upload it
    assert accounts.new_id("me@x.org", "local") != first  # someone else's archive
    again = accounts.create_local("me@x.test", "Me")
    assert again.id == first
    # What was imported into the mail that was kept is still known.
    assert svc.store.imported(first, ["sha256:1"]) == {"sha256:1": {"inbox"}}
    accounts.delete(again, delete_mail=True)
    assert svc.store.imported(first, ["sha256:1"]) == {}


# --- the source may go: only when all of it is in ------------------------------------


@needs_notmuch
def test_every_file_that_is_not_taken_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = service(tmp_path)
    good = tmp_path / "good" / "Inbox"
    put(good / "a.eml", eml("a", "a@x"))
    assert importer.run_import(svc, good.parent).whole
    for i, extra in enumerate((b"no mail at all", eml("Large") + b"x" * 5000)):
        put(tmp_path / f"e{i}" / "Inbox" / "a.eml", eml("a", "a@x"))
        put(tmp_path / f"e{i}" / "Inbox" / "b.eml", extra)
        monkeypatch.setattr(importer, "MAX_MESSAGE", 4000)
        report = importer.run_import(svc, tmp_path / f"e{i}")
        assert (report.skipped, report.whole) == (1, False), report.to_dict()


@needs_notmuch
def test_mail_deleted_since_is_not_called_there(tmp_path: Path) -> None:
    svc = service(tmp_path)
    for name in ("a", "b", "c"):
        put(tmp_path / "e" / "Inbox" / f"{name}.eml", eml(name, f"{name}@x"))
    late = eml("No id", None).replace(b"10:00:00", b"11:30:00")
    put(tmp_path / "e" / "Inbox" / "d.eml", late)
    assert importer.run_import(svc, tmp_path / "e").whole
    assert importer.run_import(svc, tmp_path / "e").whole
    for path in (svc.nm.mail_dir / "INBOX" / "cur").iterdir():
        if b"Subject: b" in path.read_bytes() or b"No id" in path.read_bytes():
            path.unlink()
    report = importer.run_import(svc, tmp_path / "e")
    assert (report.imported, report.duplicates, report.gone) == (0, 4, 2)
    assert not report.whole and "2 messages were deleted here" in report.errors[-1]


@needs_notmuch
def test_two_overlapping_exports_in_a_new_archive_are_all_in(tmp_path: Path) -> None:
    for export, names in (("TutaExport-2026-10-27", "ab"), ("TutaExport-2026-12-21", "abc")):
        for name in names:
            put(tmp_path / "e" / export / "Inbox" / f"{name}.eml", eml(name, f"{name}@x"))
    report = importer.run_import(service(tmp_path), tmp_path / "e")
    assert (report.imported, report.duplicates, report.gone) == (3, 2, 0)
    assert report.whole, report.errors


@needs_notmuch
def test_mail_deleted_since_is_seen_also_while_other_mail_uploads(tmp_path: Path) -> None:
    """A newer export on top of the last one, into an IMAP account."""
    svc = service(tmp_path, local=False)
    for name in ("kept", "deleted"):
        put(tmp_path / "e" / "Inbox" / f"{name}.eml", eml(name, f"{name}@x"))
    assert importer.run_import(svc, tmp_path / "e").imported == 2
    # Still on their way: neither is called deleted.
    assert importer.run_import(svc, tmp_path / "e").whole
    for op in svc.store.pending_ops("a"):  # uploaded, but not fetched yet
        svc.store.mark_uploaded("a", *op["payload"]["imported"], dest="INBOX")
        svc.store.finish_op(op["id"])
    assert importer.run_import(svc, tmp_path / "e").whole
    # The next sync brought them down, and one was deleted since.
    svc.store.set_meta("fetched:a", str(time.time() + 1))
    localstore.deliver(svc.nm.mail_dir, "INBOX", eml("kept", "kept@x"))
    svc.nm.new()
    put(tmp_path / "e" / "Inbox" / "new.eml", eml("new", "new@x"))
    report = importer.run_import(svc, tmp_path / "e")
    assert (report.imported, report.duplicates, report.gone) == (1, 2, 1)
    assert not report.whole


@needs_notmuch
def test_what_is_here_may_not_be_on_a_server_that_had_errors(tmp_path: Path) -> None:
    svc = service(tmp_path, local=False)
    for folder, name in (("INBOX", "a"), ("Work", "b"), ("Work", "c")):
        localstore.deliver(svc.nm.mail_dir, folder, eml(name, f"{name}@x"))
        put(tmp_path / "e" / folder / f"{name}.eml", eml(name, f"{name}@x"))
    svc.nm.new()

    def after(error: str, folders: dict[str, float] | None) -> importer.Report:
        state = json.dumps({"error": error, "folders": folders})
        svc.store.set_meta("partial:a", state)
        return importer.run_import(svc, tmp_path / "e")

    # Another server, or something mbsync does not say of which folder.
    report = after("the mail server was changed", None)
    assert (report.imported, report.duplicates, report.whole) == (0, 3, False)
    assert "the mail server was changed" in report.errors[-1]
    svc.store.forget_imports("a")
    # A folder that was deleted on the server: only its mail is missing there.
    report = after("Some messages could not be synced", {"Work": 0})
    assert (report.imported, report.duplicates, report.whole) == (2, 1, True), report.errors
    assert {op["payload"]["dest"] for op in svc.store.pending_ops("a")} == {"Work"}


@needs_notmuch
def test_an_import_in_doubt_is_not_the_last_word(tmp_path: Path) -> None:
    """ "Sync, and import again" has to bring what the new server lacks."""
    svc = service(tmp_path, local=False)
    path = localstore.deliver(svc.nm.mail_dir, "INBOX", eml("a", "a@x"))
    svc.nm.new()
    put(tmp_path / "e" / "INBOX" / "a.eml", eml("a", "a@x"))
    svc.store.set_meta("partial:a", json.dumps({"error": "server changed", "folders": None}))
    assert not importer.run_import(svc, tmp_path / "e").whole
    svc.store.set_meta("partial:a", json.dumps({"error": "some failed", "folders": {"INBOX": 0}}))
    assert importer.run_import(svc, tmp_path / "e").imported == 1
    [op] = svc.store.pending_ops("a")
    assert op["payload"]["again"] is False  # looked for once more before it goes up
    path.unlink()


@needs_notmuch
def test_a_shared_message_id_does_not_hide_deleted_mail(tmp_path: Path) -> None:
    svc = service(tmp_path)
    put(tmp_path / "e" / "Sent" / "a.eml", eml("My post", "list@x"))
    put(tmp_path / "e" / "Lists" / "a.eml", eml("My post, with a footer", "list@x"))
    assert importer.run_import(svc, tmp_path / "e").whole
    [copy] = (svc.nm.mail_dir / "Lists" / "cur").iterdir()
    copy.unlink()
    report = importer.run_import(svc, tmp_path / "e")
    assert (report.duplicates, report.gone, report.whole) == (2, 1, False)


@needs_notmuch
@pytest.mark.parametrize("zone", ["", " -0000", " +0000"])
def test_mail_without_an_id_is_found_by_its_date_in_any_time_zone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, zone: str
) -> None:
    """A date without a zone was read as this computer's time; notmuch reads
    UTC. The mail was called deleted, and imported again."""
    svc = service(tmp_path)
    put(tmp_path / "e" / "INBOX" / "a.eml", eml("Scan").replace(b" +0000", zone.encode()))
    localstore.deliver(svc.nm.mail_dir, "INBOX", (tmp_path / "e/INBOX/a.eml").read_bytes())
    svc.nm.new()
    try:
        monkeypatch.setenv("TZ", "Europe/Berlin")
        time.tzset()
        for _ in range(2):
            report = importer.run_import(svc, tmp_path / "e")
            assert (report.duplicates, report.gone, report.whole) == (1, 0, True)
    finally:
        monkeypatch.undo()
        time.tzset()


@needs_notmuch
def test_mail_that_was_there_and_deleted_since_stays_deleted_in_each_folder(
    tmp_path: Path,
) -> None:
    """The same file in Sent and in a project's folder; the account had the
    project's. Deleted there, it came back with the next import."""
    svc = service(tmp_path)
    localstore.deliver(svc.nm.mail_dir, "Projekt", eml("Offer", "offer@x"))
    svc.nm.new()
    for folder in ("Projekt", "Sent"):
        put(tmp_path / "e" / folder / "a.eml", eml("Offer", "offer@x"))
    report = importer.run_import(svc, tmp_path / "e")
    assert (report.imported, report.duplicates) == (1, 1)
    [there] = (svc.nm.mail_dir / "Projekt").glob("*/*")
    there.unlink()
    svc.nm.new()
    assert importer.run_import(svc, tmp_path / "e").imported == 0


@needs_notmuch
def test_a_copy_that_the_server_changed_is_the_same_mail_still(tmp_path: Path) -> None:
    """But not one of another day: some devices give all their mail one
    Message-ID, and go on sending."""
    svc = service(tmp_path, local=False)
    raw = eml("Report", "nas@x")
    put(tmp_path / "e" / "Lists" / "a.eml", raw)
    assert importer.run_import(svc, tmp_path / "e").imported == 1
    [op] = svc.store.pending_ops("a")
    svc.store.finish_op(op["id"])
    svc.store.mark_uploaded("a", *op["payload"]["imported"], "Lists")
    svc.store.set_meta("fetched:a", str(time.time() + 1))
    for change, gone in ((b"2024", 0), (b"2025", 1)):
        copy = raw.replace(b"Report\r\n", b"[EXT] Report\r\n").replace(b"2024", change)
        assert copy != raw
        path = localstore.deliver(svc.nm.mail_dir, "Lists", copy)
        svc.nm.new()
        report = importer.run_import(svc, tmp_path / "e")
        assert (report.duplicates, report.gone, report.whole) == (1, gone, not gone)
        path.unlink()


@needs_notmuch
def test_mail_deleted_from_an_archive_is_missed_beside_one_with_its_id(tmp_path: Path) -> None:
    svc = service(tmp_path)
    localstore.deliver(svc.nm.mail_dir, "INBOX", eml("Friday", "nas@x"))
    put(tmp_path / "e" / "Reports" / "a.eml", eml("Monday", "nas@x"))
    assert importer.run_import(svc, tmp_path / "e").whole
    [stored] = (svc.nm.mail_dir / "Reports" / "cur").iterdir()
    stored.unlink()
    svc.nm.new()
    report = importer.run_import(svc, tmp_path / "e")
    assert (report.gone, report.whole) == (1, False), report.to_dict()


@needs_notmuch
def test_what_went_to_a_folder_that_no_longer_syncs_is_not_vouched_for(tmp_path: Path) -> None:
    svc = service(tmp_path, local=False)
    put(tmp_path / "e" / "Work" / "a.eml", eml("a", "a@x"))
    state = {"error": "some failed", "folders": {"Work": time.time()}}
    svc.store.set_meta("partial:a", json.dumps(state))
    assert importer.run_import(svc, tmp_path / "e").whole  # it goes up now
    [op] = svc.store.pending_ops("a")
    svc.store.mark_uploaded("a", *op["payload"]["imported"], dest="Work")
    svc.store.finish_op(op["id"])
    svc.store.set_meta("fetched:a", str(time.time() + 1))
    report = importer.run_import(svc, tmp_path / "e")
    assert (report.duplicates, report.gone, report.whole) == (1, 0, False)
    assert "uploaded to folders that no longer sync (Work)" in report.errors[-1]


@needs_notmuch
def test_mail_in_a_renamed_folder_is_still_there(tmp_path: Path) -> None:
    svc = service(tmp_path, local=False)
    for folder in ("Kunden", "Clients"):  # renamed elsewhere: mbsync leaves the old one
        localstore.deliver(svc.nm.mail_dir, folder, eml("a", "a@x"))
    svc.nm.new()
    put(tmp_path / "e" / "Kunden" / "a.eml", eml("a", "a@x"))
    svc.store.set_meta("partial:a", json.dumps({"error": "some failed", "folders": {"Kunden": 0}}))
    report = importer.run_import(svc, tmp_path / "e")
    assert (report.imported, report.duplicates, report.gone, report.whole) == (0, 1, 0, True)


def test_changing_the_server_forgets_only_what_went_to_the_old_one(tmp_path: Path) -> None:
    svc = service(tmp_path, local=False)
    svc.store.mark_imported("a", "sha256:up", "inbox", "c1", None)
    waiting = {"ids": [], "imported": ["sha256:waits", "inbox"]}
    svc.store.mark_imported("a", "sha256:waits", "inbox", "c2", waiting)
    assert svc.store.contents_on_their_way("a", 0) == {"c2"}
    svc.store.forget_imports("a", uploaded=True)
    assert set(svc.store.imported("a", ["sha256:up", "sha256:waits"])) == {"sha256:waits"}


def test_a_long_queue_does_not_hold_up_the_server(tmp_path: Path) -> None:
    store = service(tmp_path, local=False).store
    with store.transaction() as conn:
        for i in range(20_000):
            digest, payload = f"sha256:{i}", json.dumps({"imported": [f"sha256:{i}", "inbox"]})
            row = ("a", digest, "inbox", f"c{i}", 1.0)
            conn.execute(
                "INSERT INTO imported_messages (account, digest, folder, content, created) "
                "VALUES (?, ?, ?, ?, ?)",
                row,
            )
            conn.execute(
                "INSERT INTO pending_ops (account, op, payload, created) VALUES ('a', 'import', ?, 1)",
                (payload,),
            )
    start = time.monotonic()
    assert len(store.contents_on_their_way("a", 0)) == 20_000
    assert time.monotonic() - start < 2  # 254 s, asked the other way round


def test_an_account_added_again_is_doubted_until_it_syncs(tmp_path: Path) -> None:
    svc = service(tmp_path, local=False)
    svc.store.mark_imported("a", "sha256:1", "inbox", "c", None)
    svc.nm.mail_dir.mkdir(parents=True, exist_ok=True)
    svc.accounts.delete(svc.account)
    same = service(tmp_path, local=False)
    assert same.store.imported("a", ["sha256:1"]) and same.store.get_meta("partial:a")
    same.accounts.delete(same.account)
    moved = Account(id="a", email="me@x.test", imap=Server("imap.new.test", 993, "ssl", "me"))
    same.accounts.save(moved, imap_password="pw")
    assert not same.store.imported("a", ["sha256:1"])  # that went to the old server


@needs_notmuch
def test_message_ids_notmuch_does_not_keep_are_found_by_date(tmp_path: Path) -> None:
    svc = service(tmp_path)
    for i, mid in enumerate(("x" * 250 + "@x", "Or\xfdun@x")):
        raw = eml(f"odd {i}", "odd@x").replace(b"odd@x", mid.encode("latin-1"))
        put(tmp_path / "e" / "Inbox" / f"{i}.eml", raw.replace(b"10:00:00", b"10:00:0%d" % i))
    assert importer.run_import(svc, tmp_path / "e").whole
    report = importer.run_import(svc, tmp_path / "e")
    assert (report.duplicates, report.gone, report.whole) == (2, 0, True)


@needs_notmuch
def test_no_import_while_the_index_is_missing(tmp_path: Path) -> None:
    svc = service(tmp_path)
    importer.check_ready(svc)  # a new archive: no mail, nothing to index
    localstore.deliver(svc.nm.mail_dir, "INBOX", eml("a", "a@x"))
    shutil.rmtree(svc.nm.mail_dir / ".notmuch", ignore_errors=True)
    with pytest.raises(importer.ImportError_, match="index is being built"):
        importer.check_ready(svc)
    svc.nm.new()
    importer.check_ready(svc)


@needs_notmuch
def test_what_is_added_during_the_import_is_noticed(tmp_path: Path) -> None:
    root = tmp_path / "e"
    put(root / "Inbox" / "a.eml", eml("a", "a@x"))

    def exporting(report: importer.Report) -> None:
        put(root / "Inbox" / "b.eml", eml("b", "b@x"))
        put(root / "Work" / "c.eml", eml("c", "c@x"))

    svc = service(tmp_path)
    report = importer.run_import(svc, root, on_progress=exporting)
    assert (report.imported, report.added, report.whole) == (1, 2, False)
    report = importer.run_import(svc, root)
    assert (report.imported, report.whole) == (2, True)


@needs_notmuch
def test_a_mailbox_in_use_is_not_added_to_by_reading_its_mail(tmp_path: Path) -> None:
    new = put(tmp_path / "INBOX" / "new" / "1700000000.M1P1.x", eml("a", "a@x"))
    (tmp_path / "INBOX" / "cur").mkdir()

    def read(report: importer.Report) -> None:
        if new.exists():
            new.rename(tmp_path / "INBOX" / "cur" / "1700000000.M1P1.x:2,S")

    report = importer.run_import(service(tmp_path / "d"), tmp_path / "INBOX", on_progress=read)
    assert (report.imported, report.added, report.whole) == (1, 0, True)


@needs_notmuch
def test_mail_stored_compressed_or_with_junk_in_front_is_read(tmp_path: Path) -> None:
    """Dovecot's compression plugin keeps messages packed in the Maildir."""
    import bz2
    import gzip

    cur = tmp_path / "Maildir" / "cur"
    mails = {
        "1": gzip.compress(eml("gzip", "1@x")),
        "2": bz2.compress(eml("bzip2", "2@x")),
        "3": b"\xef\xbb\xbf" + eml("mark", "3@x"),
        "4": b"\r\n\r\n" + eml("blank", "4@x"),
        "5": gzip.compress(eml("damaged", "5@x"))[:-20],
        "6": gzip.compress(b"\0" * (importer.MAX_MESSAGE + 10)),
    }
    try:
        from compression import zstd
    except ImportError:
        pass
    else:
        mails["7"] = zstd.compress(eml("zstd", "7@x"))
    for name, raw in mails.items():
        put(cur / f"170000000{name}.M1P1.old:2,S", raw)
    svc = service(tmp_path)
    report = importer.run_import(svc, tmp_path / "Maildir")
    assert (report.imported, report.skipped) == (len(mails) - 2, 2), report.errors
    stored = [p.read_bytes() for p in (svc.nm.mail_dir / "INBOX" / "cur").iterdir()]
    assert all(raw.startswith(b"From: ") for raw in stored)


@needs_notmuch
def test_one_damaged_file_does_not_end_the_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import errno

    for name in ("a", "b", "c"):
        put(tmp_path / "e" / "Inbox" / f"{name}.eml", eml(name, f"{name}@x"))
    opened = importer._open_below

    def bad_sector(root: Path, path: Path) -> int:
        if path.name == "b.eml":
            raise OSError(errno.EIO, "Input/output error")
        return opened(root, path)

    monkeypatch.setattr(importer, "_open_below", bad_sector)
    report = importer.run_import(service(tmp_path), tmp_path / "e")
    assert (report.state, report.imported, report.unreadable) == ("done", 2, 1)
    assert not report.whole and "NOT READ, Input/output error" in report.errors[0]


# --- the same mail -----------------------------------------------------------------


@needs_notmuch
def test_mail_sent_to_yourself_is_there_in_both_places(tmp_path: Path) -> None:
    """notmuch keeps one message for the copies in Sent and in the inbox."""
    svc = service(tmp_path)
    note = eml("Note", "note@x", sender="me@x.test")
    for folder in ("INBOX", "Sent"):
        localstore.deliver(svc.nm.mail_dir, folder, note)
        put(tmp_path / "e" / folder / "a.eml", note)
    svc.nm.new()
    assert report_of(svc, tmp_path / "e") == (0, 2)


@needs_notmuch
def test_mail_without_a_usable_message_id_is_recognised(tmp_path: Path) -> None:
    svc = service(tmp_path)
    bare = eml("Bare", None).replace(b"Subject:", b"Message-ID: bare@x.test\r\nSubject:")
    for name, raw in (("a", eml("None", None)), ("b", bare)):
        # mbsync adds a line of its own to what it brings down.
        localstore.deliver(svc.nm.mail_dir, "INBOX", b"X-TUID: 7qgt81FTr8zf\r\n" + raw)
        put(tmp_path / "e" / "Inbox" / f"{name}.eml", raw)
    svc.nm.new()
    assert report_of(svc, tmp_path / "e") == (0, 2)


@needs_notmuch
@pytest.mark.parametrize(
    "head",
    [
        "",
        "Message-ID: abc@x\n",
        "Message-ID: <>\n",
        "Message-ID: <Grüße@x>\n",
        "Message-ID: <a b@x>\n",
        f"Message-ID: <{'a' * 200}@x>\n",
        "Date: yesterday\n",
        "Date: Mon, 1 Jan 2024 24:00:00 +0000\n",
    ],
    ids=["none", "bare", "empty", "umlaut", "space", "long", "no date", "odd date"],
)
def test_mail_with_an_odd_head_is_not_called_deleted(tmp_path: Path, head: str) -> None:
    """Two files of one message, neither of which notmuch can be asked for."""
    svc, src = service(tmp_path), tmp_path / "src"
    raw = f"From: a@x.test\nTo: me@x.test\nSubject: odd\n{head}\nbody\n".encode()
    for name in ("1700000001.M1P1.h:2,S", "1700000002.M1P1.h:2,S"):
        put(src / ".Work" / "cur" / name, raw)
    (src / "cur").mkdir()
    first, second = importer.run_import(svc, src), importer.run_import(svc, src)
    assert len(list(svc.nm.mail_dir.rglob("cur/*"))) == 1
    assert (first.gone, second.gone, first.whole, second.whole) == (0, 0, True, True)


def test_reading_odd_files_takes_no_time(tmp_path: Path) -> None:
    import gzip

    parts = put(tmp_path / "parts", gzip.compress(b"") * 100_000)
    start = time.monotonic()
    with pytest.raises(importer.NotMail):
        importer.read_message(parts)
    folded = b"From: a@x\nSubject: x" + b"\n y" * 300_000 + b"\nMessage-ID: <long@x>\n\nbody\n"
    assert importer.read_message(put(tmp_path / "folded", folded)).raw == folded
    assert importer.content_of(folded) != importer.content_of(folded.replace(b"long@x", b"l@x"))
    assert time.monotonic() - start < 2


@needs_notmuch
def test_a_device_that_sends_the_same_text_every_night_sends_many_mails(tmp_path: Path) -> None:
    svc = service(tmp_path)
    undated = eml("Backup OK", None).replace(b"Date: Mon, 1 Jan 2024 10:00:00 +0000\r\n", b"")
    for night in ("1 Jan", "2 Jan", "1 Feb", "2 Feb"):
        received = f"Received: from nas by mail; {night} 2024 03:00:00 +0000\r\n".encode()
        put(tmp_path / night[2:] / "Inbox" / f"{night}.eml", received + undated)
    assert report_of(svc, tmp_path / "Jan") == (2, 0)
    assert report_of(svc, tmp_path / "Feb") == (2, 0)


@needs_notmuch
def test_mail_restored_from_the_bin_elsewhere_comes_out_of_it_here(tmp_path: Path) -> None:
    svc = service(tmp_path)
    put(tmp_path / "one" / "Trash" / "a.eml", eml("Oops", "oops@x"))
    put(tmp_path / "two" / "Inbox" / "a.eml", eml("Oops", "oops@x"))
    assert report_of(svc, tmp_path / "one") == (1, 0)
    assert report_of(svc, tmp_path / "two") == (1, 0)
    # The other way round it stays: an import never moves anything.
    put(tmp_path / "three" / "Inbox" / "b.eml", eml("Kept", "kept@x"))
    put(tmp_path / "four" / "Trash" / "b.eml", eml("Kept", "kept@x"))
    assert report_of(svc, tmp_path / "three") == (1, 0)
    assert report_of(svc, tmp_path / "four") == (0, 1)


@needs_notmuch
def test_undo_leaves_the_copy_a_folder_already_had(app_client: TestClient) -> None:
    ctx = app_client.app.state.ctx  # type: ignore[attr-defined]
    aid = app_client.post("/api/accounts/local", json={"email": "me@tuta.io"}).json()["id"]
    svc = ctx.service(aid)
    for folder in ("INBOX", "Archive"):
        localstore.deliver(svc.nm.mail_dir, folder, eml("Bill", "bill@x"))
    sync(app_client, aid)

    def files(folder: str) -> int:
        return len(list((svc.nm.mail_dir / folder / "cur").glob("*")))

    for action, source, expected in (("archive", "inbox", (0, 2)), ("inbox", "archive", (1, 1))):
        body = {"action": action, "message_ids": ["bill@x"], "source": source}
        r = app_client.post(f"/api/accounts/{aid}/actions", json=body)
        assert r.status_code == 200, r.text
        sync(app_client, aid)
        assert (files("INBOX"), files("Archive")) == expected
    # Moved on rather than back, all of it goes.
    for action, source in (("archive", "inbox"), ("trash", "archive")):
        body = {"action": action, "message_ids": ["bill@x"], "source": source}
        assert app_client.post(f"/api/accounts/{aid}/actions", json=body).status_code == 200
        sync(app_client, aid)
    assert (files("INBOX"), files("Archive"), files("Trash")) == (0, 0, 2)


@needs_notmuch
def test_a_failed_lookup_is_not_a_missing_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from metomail import actions
    from metomail.notmuch import NotmuchError

    svc = service(tmp_path)
    svc.store.enqueue_op(
        svc.account.id, "move", {"ids": ["a@x"], "sources": ["INBOX"], "dest": "Archive"}
    )

    def broken(*a: Any, **kw: Any) -> list[str]:
        raise NotmuchError("timed out")

    monkeypatch.setattr(svc.nm, "search_files", broken)
    assert actions.run_pending(svc) == (0, 1)
    assert svc.store.count_pending_ops(svc.account.id) == 1
