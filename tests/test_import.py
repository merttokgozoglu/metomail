"""Importing Tuta exports and Maildir backups, and the local archive they can
go into. The IMAP side (uploads checked on the server) is in
tests/integration/test_import_imap.py."""

from __future__ import annotations

import os
import shutil
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from metomail import importer, localstore
from metomail.accounts import Account, AccountError, Accounts, Server
from metomail.agents import route_scope
from metomail.imap import encode_mutf7
from metomail.maildir import write_notmuch_config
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
    assert source.root.name == "TutaExport-2026-12-21"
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
    root = maildir(tmp_path / "backup" / "Maildir")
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
    assert source.root == root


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
    assert names == {"inbox", "Say _hi__now", "_cur"}  # a dot folder is never read


def test_links_are_never_followed(tmp_path: Path) -> None:
    secret = put(tmp_path / "secret" / "passwd.eml", eml("secret", "secret@x"))
    root = tmp_path / "export"
    put(root / "Inbox" / "a.eml", eml("a", "a@x"))
    (root / "Inbox" / "link.eml").symlink_to(secret)
    (root / "Elsewhere").symlink_to(secret.parent)
    files = [p.name for f in importer.scan(root).folders for p, _ in f.files]
    assert files == ["a.eml"]
    assert importer.read_message(root / "Inbox" / "link.eml") is None


def test_what_is_not_mail_is_skipped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert importer.read_message(put(tmp_path / "a.eml", b"\x89PNG\r\n\x1a\n binary")) is None
    assert importer.read_message(put(tmp_path / "b.eml", b"")) is None
    assert importer.read_message(put(tmp_path / "c.eml", b"Hello: x\n\nno mail")) is None
    # An mbox separator line in front is dropped.
    raw = importer.read_message(put(tmp_path / "e.eml", b"From a@x Mon Jan 1\n" + eml("e")))
    assert raw is not None and raw.startswith(b"From: ")
    monkeypatch.setattr(importer, "MAX_MESSAGE", 100)
    assert importer.read_message(put(tmp_path / "d.eml", eml("x" * 200))) is None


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
    assert time.localtime(importer.arrival(path, raw, "tuta"))[:6] == (2025, 4, 21, 14, 44, 37)
    other = put(tmp_path / "x.eml", raw)
    assert importer.arrival(other, raw, "tuta") == 1704103200.0  # the Date header
    assert importer.arrival(other, raw, "maildir") == pytest.approx(OLD)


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
    assert importer.user_folder(account, ("Arşiv 2.0", "Eski")) == "INBOX/Ar&AV8-iv 2_0/Eski"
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
    assert app_client.get(f"/api/accounts/{acct['id']}/import").json() == {"state": "idle"}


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
    assert _tags(svc, f'folder:"{encode_mutf7("Gönderilmiş Öğeler")}/Eski"') == 1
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
    assert ctx.store.imported(aid, ["x"]) == set()


# --- from review --------------------------------------------------------------


def test_odd_times_are_no_arrival(tmp_path: Path) -> None:
    raw = eml("x").replace(b"Mon, 1 Jan 2024", b"Mon, 1 Jan 1900")
    assert importer.arrival(put(tmp_path / "0001-01-01-00h00m00s-a.eml", raw), raw, "tuta") is None
    future = put(tmp_path / "x.eml", raw, mtime=time.time() + 10 * 86400)
    assert importer.arrival(future, raw, "maildir") is None
    # A file from the future is not "still being written" forever.
    assert importer.read_message(future) is not None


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
    sizes = [len(b) for b in imp._batches(source.folders[0].files)]
    assert sizes == [2, 2, 1]


def test_a_refused_upload_can_be_imported_again(tmp_path: Path) -> None:
    from metomail import actions

    svc = service(tmp_path, local=False)
    raw = eml("Refused", "refused@x")
    actions.Actions(svc).queue_file("INBOX", raw, digest=importer.digest(raw))
    svc.store.mark_imported("a", [importer.digest(raw)])
    op = svc.store.pending_ops("a")[0]
    op["attempts"] = actions.MAX_ATTEMPTS - 1
    actions._fail(svc.store, svc, op, "over quota")
    assert svc.store.imported("a", [importer.digest(raw)]) == set()
    assert list((svc.accounts.dir("a") / "outbox" / "failed").iterdir())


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
