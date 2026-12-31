"""A local archive's own files: folder names in any language, whatever mbsync
is installed, and moves beside a running import."""

from __future__ import annotations

import base64
import gzip
import shutil
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from metomail import importer, localstore, mbsync
from metomail.maildir import ensure_database
from metomail.notmuch import Notmuch
from metomail.service import AccountService
from tests.conftest import sync
from tests.test_import import eml, put, service

needs_notmuch = pytest.mark.skipif(not shutil.which("notmuch"), reason="needs notmuch")
pytestmark = needs_notmuch


def _archive(app_client: TestClient) -> tuple[str, AccountService]:
    r = app_client.post("/api/accounts/local", json={"email": "me@tuta.io"})
    assert r.status_code == 201, r.text
    aid = r.json()["id"]
    return aid, app_client.app.state.ctx.service(aid)  # type: ignore[attr-defined]


def _act(app_client: TestClient, aid: str, action: str, mid: str, **more: Any) -> None:
    body = {"action": action, "message_ids": [mid], **more}
    r = app_client.post(f"/api/accounts/{aid}/actions", json=body)
    assert r.status_code == 200, r.text
    assert sync(app_client, aid)["state"] == "idle"


def eml_subject(raw: bytes) -> str:
    return raw.split(b"Subject: ")[1].split(b"\r\n")[0].decode()


def _where(svc: AccountService) -> dict[str, str]:
    """Each message's subject and the folder its file is in."""
    mail = svc.nm.mail_dir
    return {
        p.read_text().split("Subject: ")[1].split("\n")[0]: p.parent.parent.relative_to(
            mail
        ).as_posix()
        for p in mail.rglob("cur/*")
    }


@pytest.mark.parametrize("isync", [(1, 4), (1, 5)])
@pytest.mark.parametrize("name", ["Müşteriler", "R&D", "Çalışma/2024"])
def test_mail_moves_out_of_and_into_a_folder_of_any_name(
    app_client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    isync: tuple[int, int],
) -> None:
    """1.5.0 looked for the folder under a mail server's spelling: nothing left
    it, though the web UI said so, and what was moved there went to a second
    folder, "M&APwBXw-teriler"."""
    monkeypatch.setattr(mbsync, "version", lambda: isync)
    aid, svc = _archive(app_client)
    root = tmp_path / "e" / "TutaExport-2026-01-01"
    put(root / name / "a.eml", eml("Plan", "plan@x"))
    put(root / "Inbox" / "b.eml", eml("Move", "move@x"))
    assert importer.run_import(svc, tmp_path / "e").whole
    sync(app_client, aid)
    [row] = app_client.get(f"/api/accounts/{aid}/sidebar").json()["folders"]
    assert (row["name"], row["display"]) == (name, name)
    _act(app_client, aid, "move", "move@x", source="inbox", folder=name)
    assert _where(svc) == {"Plan": name, "Move": name}
    _act(app_client, aid, "trash", "plan@x", source=f"folder:{name}")
    assert _where(svc) == {"Plan": "Trash", "Move": name}
    _act(app_client, aid, "inbox", "plan@x", source="trash")
    assert _where(svc) == {"Plan": "INBOX", "Move": name}


def test_folders_in_a_servers_spelling_get_their_own_names(app_client: TestClient) -> None:
    """What 1.5.0 left: mail in "M&APw-nih" beside "Münih", labels and all."""
    aid, svc = _archive(app_client)
    mail = svc.nm.mail_dir
    files = {
        "Münih": "here",
        "M&APw-nih": "strayed",
        "M&APw-nih/B&APw-ro": "below",
        "M&-APw-nih": "twice",
        "R&-D": "and",
        "R&D": "own",
        "Tom&Jerry-Fans": "as it is",
        "Foto&Shopping-Liste": "photos",  # which can be read as a spelling
        "G&APY-ttingen": "imported",
        "INBOX/B&APw-ro": "in the inbox",
        "&kc2JgTAAaEhO9g-": "with a wide blank",
    }
    for folder, subject in files.items():
        localstore.deliver(mail, folder, eml(subject, f"{subject.replace(' ', '-')}@x"), "FS")
    # The same file name on both sides.
    [there] = (mail / "Münih" / "cur").iterdir()
    twin = mail / "M&APw-nih" / "cur" / there.name
    twin.write_bytes(eml("twin", "twin@x"))
    svc.nm.new()
    svc.nm.tag("*", add=["Kept"])
    svc.store.delete_meta(f"names:{aid}")  # as after an upgrade
    svc.store.mark_imported(aid, "sha256:1", "Göttingen", "1", None)
    svc.store.mark_imported(aid, "sha256:2", "Foto&Shopping-Liste", "2", None)
    svc.store.mark_imported(aid, "sha256:3", "Inbox/Büro", "3", None)
    svc.store.mark_imported(aid, "sha256:4", "重要\u3000案件", "4", None)
    assert sync(app_client, aid)["state"] == "idle"
    assert _where(svc) == {
        "here": "Münih",
        "strayed": "Münih",
        "twin": "Münih",
        "below": "Münih/Büro",
        "twice": "Münih",
        "and": "R&D",
        "own": "R&D",
        "as it is": "Tom&Jerry-Fans",
        "photos": "Foto&Shopping-Liste",
        "imported": "Göttingen",
        "in the inbox": "INBOX/Büro",
        "with a wide blank": "重要\u3000案件",
    }
    assert svc.nm.count("tag:Kept and tag:flagged") == 12
    assert {p.name for p in mail.iterdir() if "&" in p.name} == {
        "R&D",
        "Tom&Jerry-Fans",
        "Foto&Shopping-Liste",
    }
    sync(app_client, aid)  # finds nothing left to do, so this was the last time
    localstore.deliver(mail, "M&APw-nih", eml("later", "later@x"))
    sync(app_client, aid)
    assert _where(svc)["later"] == "M&APw-nih"


def test_changes_queued_under_a_servers_spelling_are_carried_out(app_client: TestClient) -> None:
    """Queued by 1.5.0, or by a page that was open while the names changed."""
    aid, svc = _archive(app_client)
    mail = svc.nm.mail_dir
    for i in range(3):
        localstore.deliver(mail, "M&APw-nih", eml(f"m{i}", f"m{i}@x"))
    localstore.deliver(mail, "INBOX", eml("n", "n@x"))
    svc.store.mark_imported(aid, "sha256:1", "Münih", "1", None)
    svc.store.delete_meta(f"names:{aid}")

    def queue(mid: str, source: str, dest: str) -> None:
        payload = {"ids": [mid], "sources": [source], "dest": dest}
        svc.store.enqueue_op(aid, "move", payload)

    queue("m0@x", "M&APw-nih", "Trash")
    sync(app_client, aid)
    assert _where(svc) == {"m0": "Trash", "m1": "Münih", "m2": "Münih", "n": "INBOX"}
    queue("m1@x", "M&APw-nih", "Archive")
    queue("n@x", "INBOX", "M&APw-nih")
    sync(app_client, aid)
    assert _where(svc) == {"m0": "Trash", "m1": "Archive", "m2": "Münih", "n": "Münih"}


def test_an_archive_keeps_the_names_it_was_given(app_client: TestClient, tmp_path: Path) -> None:
    """Also when it is removed with its mail kept, and added again."""
    put(tmp_path / "e" / "TutaExport-2026-01-01" / "R&-D" / "a.eml", eml("a", "a@x"))
    put(tmp_path / "e" / "TutaExport-2026-01-01" / "R&D" / "b.eml", eml("b", "b@x"))
    aid, svc = _archive(app_client)
    assert importer.run_import(svc, tmp_path / "e").whole
    for _ in range(2):
        sync(app_client, aid)
        assert _where(svc) == {"a": "R&-D", "b": "R&D"}
        assert app_client.delete(f"/api/accounts/{aid}").status_code == 200
        aid, svc = _archive(app_client)


def test_a_folder_that_cannot_get_its_name_keeps_its_mail(app_client: TestClient) -> None:
    aid, svc = _archive(app_client)
    mail = svc.nm.mail_dir
    for i in range(2):
        localstore.deliver(mail, "M&APw-nih", eml(f"m{i}", f"m{i}@x"))
    (mail / "Münih").write_text("a file")
    svc.store.mark_imported(aid, "sha256:1", "Münih", "1", None)
    svc.store.delete_meta(f"names:{aid}")
    for _ in range(2):
        assert sync(app_client, aid)["state"] == "idle"
        assert _where(svc) == {"m0": "M&APw-nih", "m1": "M&APw-nih"}
    (mail / "Münih").unlink()  # it was tried again, and now it can
    sync(app_client, aid)
    assert _where(svc) == {"m0": "Münih", "m1": "Münih"}


def test_different_mail_with_one_message_id_is_not_deleted_together(
    app_client: TestClient, tmp_path: Path
) -> None:
    """A scanner that gives all its mail one Message-ID: the web UI shows one of
    the two, and deleting it for good took the other along unseen."""
    aid, svc = _archive(app_client)
    put(tmp_path / "e" / "Inbox" / "a.eml", eml("Scan", "scan@device") + b"page one\r\n")
    put(tmp_path / "e" / "Inbox" / "b.eml", eml("Contract", "scan@device") + b"page two\r\n")
    same = eml("Same", "same@x")
    put(tmp_path / "e" / "Inbox" / "c.eml", same)
    put(tmp_path / "e" / "Inbox" / "d.eml", b"X-Folder: other\r\n" + same)
    assert importer.run_import(svc, tmp_path / "e").whole
    sync(app_client, aid)
    for mid in ("scan@device", "same@x"):
        _act(app_client, aid, "trash", mid, source="inbox")
    _act(app_client, aid, "delete_forever", "same@x", source="trash")
    assert _where(svc) == {"Scan": "Trash", "Contract": "Trash"}
    shown = svc.raw_bytes("scan@device")
    _act(app_client, aid, "delete_forever", "scan@device", source="trash")
    [other] = _where(svc)
    assert f"Subject: {other}".encode() not in shown
    assert f"Subject: {other}".encode() in svc.raw_bytes("scan@device")
    _act(app_client, aid, "delete_forever", "scan@device", source="trash")
    assert _where(svc) == {}


def _scans(tmp_path: Path, folders: tuple[str, str] = ("Inbox", "Inbox")) -> Path:
    """Two scans of a device that gives all its mail one Message-ID. The newer
    one is read, and indexed, first."""
    root = tmp_path / "e" / "TutaExport-2026-01-01"
    for i, (name, day) in enumerate((("Contract", b"2 Jan"), ("Invoice", b"1 Jan"))):
        put(root / folders[i] / f"{i}.eml", eml(name, "scan@nas").replace(b"1 Jan", day))
    return tmp_path / "e"


def _trash(app_client: TestClient, aid: str) -> list[str]:
    """What the list shows in Trash; opening it has to show the same."""
    url = f"/api/accounts/{aid}/threads"
    rows = app_client.get(url, params={"q": "in:trash"}).json()["threads"]
    for row in rows:
        [message] = app_client.get(f"{url}/{row['thread_id']}").json()["messages"]
        assert message["subject"] == row["subject"]
    return [row["subject"] for row in rows]


def _delete_forever(app_client: TestClient, aid: str, mid: str = "scan@nas") -> dict[str, Any]:
    body = {"action": "delete_forever", "message_ids": [mid], "source": "trash"}
    r = app_client.post(f"/api/accounts/{aid}/actions", json=body)
    assert r.status_code == 200, r.text
    return r.json()


@pytest.mark.parametrize("second", ["Inbox", "Bills"])
def test_the_mail_that_the_list_shows_is_the_one_deleted_forever(
    app_client: TestClient, tmp_path: Path, second: str
) -> None:
    """Lists showed the mail indexed first, opening it the first by name, and
    that one was deleted; the list went on showing what was gone."""
    aid, svc = _archive(app_client)
    assert importer.run_import(svc, _scans(tmp_path, ("Inbox", second))).whole
    sync(app_client, aid)
    _act(app_client, aid, "trash", "scan@nas", source="inbox")
    if second != "Inbox":
        _act(app_client, aid, "trash", "scan@nas", source=f"folder:{second}")
    left = {"Contract", "Invoice"}
    while left:
        assert set(_where(svc)) == left
        [shown] = _trash(app_client, aid)
        done = _delete_forever(app_client, aid)
        assert (done["messages"], done["skipped"]) == (1, 0)
        assert sync(app_client, aid)["state"] == "idle"
        left.remove(shown)
    assert not _where(svc) and not _trash(app_client, aid)


@pytest.mark.parametrize("how", ["pressed twice", "killed"])
def test_a_deletion_carried_out_twice_deletes_one_mail(
    app_client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    aid, svc = _archive(app_client)
    assert importer.run_import(svc, _scans(tmp_path)).whole
    sync(app_client, aid)
    _act(app_client, aid, "trash", "scan@nas", source="inbox")
    [shown] = _trash(app_client, aid)
    _delete_forever(app_client, aid)
    if how == "killed":  # before the change was noted as made
        with monkeypatch.context() as patch:
            patch.setattr(svc.store, "finish_op", lambda _: 1 / 0)
            sync(app_client, aid)
        assert len(_where(svc)) == 1 and svc.store.count_pending_ops(aid)
    else:
        _delete_forever(app_client, aid)
    assert sync(app_client, aid)["state"] == "idle"
    assert _trash(app_client, aid) == list(_where(svc)) != [shown]


def test_mail_that_the_list_did_not_show_is_not_deleted(
    app_client: TestClient, tmp_path: Path
) -> None:
    """An archive from before: its lists show what was indexed first. Asked
    again, once they show what opens, it is deleted. Not while the mail that
    opens is in another folder: that one was not meant, and the one in Trash
    not seen."""
    aid, svc = _archive(app_client)
    mail = svc.nm.mail_dir
    for name, day, stem in (("Contract", b"2 Jan", "2"), ("Invoice", b"1 Jan", "1")):
        raw = eml(name, "scan@nas").replace(b"1 Jan", day)
        localstore.deliver(mail, "Trash", raw, "S", stem)
        svc.nm.new()
    sync(app_client, aid)
    done = _delete_forever(app_client, aid)
    assert (done["messages"], done["skipped"]) == (0, 1)
    assert _trash(app_client, aid) == ["Invoice"]
    assert _delete_forever(app_client, aid)["messages"] == 1
    sync(app_client, aid)
    assert _where(svc) == {"Contract": "Trash"}
    for folder in ("Bills", "INBOX", "Work"):  # whichever opens first
        localstore.deliver(mail, folder, eml(folder, "scan@nas"), "S", "0")
    sync(app_client, aid)
    opens = eml_subject(svc.raw_bytes("scan@nas"))
    _delete_forever(app_client, aid)
    _delete_forever(app_client, aid)
    sync(app_client, aid)
    assert ("Contract" in _where(svc)) == (opens != "Contract")
    assert len(_where(svc)) == 3 + (opens != "Contract")


@pytest.mark.parametrize("trashed", ["Inbox", "Lists"])
@pytest.mark.parametrize("lists", ["A lists", "Lists", "zz lists"])
def test_a_mailing_lists_copy_elsewhere_does_not_keep_mail_in_trash(
    app_client: TestClient, tmp_path: Path, trashed: str, lists: str
) -> None:
    """The list put its name before the subject. Whichever of the two opens
    first, the one in Trash can be deleted for good, and the other stays."""
    aid, svc = _archive(app_client)
    root = tmp_path / "e" / "TutaExport-2026-01-01"
    put(root / "Inbox" / "0.eml", _mail("Release", _NEWS))
    put(root / lists / "1.eml", _mail("[dev] Release", _NEWS + _FOOTER))
    assert importer.run_import(svc, tmp_path / "e").whole
    sync(app_client, aid)
    _act(
        app_client, aid, "trash", "r@x", source="inbox" if trashed == "Inbox" else f"folder:{lists}"
    )
    body = {"action": "delete_forever", "message_ids": ["r@x"], "source": "trash"}
    url = f"/api/accounts/{aid}/actions"
    if not app_client.post(url, json=body).json()["messages"]:  # what it showed was the other
        assert app_client.post(url, json=body).json()["messages"] == 1
    sync(app_client, aid)
    stays = {"[dev] Release": lists} if trashed == "Inbox" else {"Release": "INBOX"}
    assert _where(svc) == stays


def _mail(subject: str, text: str, mid: str = "r@x", more: str = "") -> bytes:
    return (
        f"From: a@x.test\r\nTo: me@x.test\r\nSubject: {subject}\r\nMessage-ID: <{mid}>\r\n"
        f"Date: Mon, 1 Jan 2024 10:00:00 +0000\r\n{more}\r\n{text}"
    ).encode()


def _html(text: str) -> str:
    return f"<html><body>{text}</body></html>\r\n"


def _with_file(subject: str, text: str | None, kind: str, content: str = "Terms") -> bytes:
    first = "" if text is None else f"--b\r\n\r\n{text}\r\n"
    parts = f"{first}--b\r\nContent-Type: {kind}\r\n\r\n{content}\r\n--b--\r\n"
    return _mail(subject, parts, more="Content-Type: multipart/mixed; boundary=b\r\n")


_FORWARDED = "From: {}@x.test\r\nSubject: Inside\r\n\r\nTerms\r\n"
_INSIDE = (
    "From: a@x.test\r\nContent-Type: text/plain; charset=utf-8\r\n"
    "Content-Transfer-Encoding: {}\r\n\r\n{}\r\n"
)


_NEWS = "Hello,\r\n\r\nthe new version is out.\r\n"
_FOOTER = "-- \r\ndev mailing list\r\nhttps://lists.x.test/dev\r\n"


@pytest.mark.parametrize(
    ("one", "other"),
    [
        # A script's mails of one second, with a Message-ID made from the time.
        (_mail("Order 17", "Order 17\r\n"), _mail("Invoice 99", "Invoice 99\r\n")),
        # A device whose clock stands still: only the text tells them apart.
        (_mail("Alarm", "Zone 1\r\n"), _mail("Alarm", "Zone 12\r\n")),
        (_mail("[NAS] Alarm", "Zone 1\r\n"), _mail("[NAS] Alarm", "Zone 2\r\n")),
        (_mail("Alarm", ""), _mail("Alarm", "Zone 2\r\n")),
        (
            _mail("Alarm", _html("<p>Zone 1</p>"), more="Content-Type: text/html\r\n"),
            _mail("Alarm", _html("<p>Zone 12</p>"), more="Content-Type: text/html\r\n"),
        ),
        (_mail("[web1] Disk full", "Full\r\n"), _mail("[web2] Disk full", "Full\r\n")),
        # A copy whose attachment was taken out: the other has the only one.
        *[
            (_mail("Contract", "See below\r\n"), _with_file("Contract", "See below\r\n", kind))
            for kind in (
                "application/pdf",
                "text/plain; name=a.txt",
                "text/plain\r\nContent-Disposition: attachment",
                "text/calendar",
                "text/csv",
                "message/rfc822",
            )
        ],
        (
            _with_file("Fwd", "Hi\r\n", "message/rfc822", _FORWARDED.format("a")),
            _with_file("Fwd", "Hi\r\n", "message/rfc822", _FORWARDED.format("b")),
        ),
        (
            _with_file("Fwd", "Hi\r\n", "message/rfc822", _INSIDE.format("8bit", "Yarın")),
            _with_file("Fwd", "Hi\r\n", "message/rfc822", _INSIDE.format("8bit", "Yarin")),
        ),
        # Subjects of old programs, in no charset or an unknown one.
        (_mail("A?ama", "").replace(b"?", b"\xfe"), _mail("A?ama", "").replace(b"?", b"\xfd")),
        (_mail("=?unknown-8bit?q?A=FEama?=", ""), _mail("=?unknown-8bit?q?A=FDama?=", "")),
        (
            _with_file("Scan", None, "application/pdf", "Order"),
            _with_file("Scan", None, "application/pdf", "Bill"),
        ),
    ],
)
@pytest.mark.parametrize("trashed", ["inbox", "other"])
@pytest.mark.parametrize("folders", [("Inbox", "Bills"), ("Bills", "Inbox"), ("Inbox", "Work")])
def test_mail_that_was_never_shown_is_not_deleted_forever(
    app_client: TestClient,
    tmp_path: Path,
    one: bytes,
    other: bytes,
    trashed: str,
    folders: tuple[str, str],
) -> None:
    """Same Message-ID, sender and Date do not make them one mail."""
    aid, svc = _archive(app_client)
    root = tmp_path / "e" / "TutaExport-2026-01-01"
    put(root / folders[0] / "0.eml", one)
    put(root / folders[1] / "1.eml", other)
    assert importer.run_import(svc, tmp_path / "e").whole
    sync(app_client, aid)
    [folder] = {*folders} - {"Inbox"}
    _act(
        app_client,
        aid,
        "trash",
        "r@x",
        source=trashed if trashed == "inbox" else f"folder:{folder}",
    )
    [path] = svc.nm.mail_dir.glob("Trash/cur/*")
    url = f"/api/accounts/{aid}/threads"
    [row] = app_client.get(url, params={"q": "in:trash"}).json()["threads"]
    [message] = app_client.get(f"{url}/{row['thread_id']}").json()["messages"]
    raw = app_client.get(f"/api/accounts/{aid}/message/raw", params={"id": message["id"]})
    assert raw.status_code == 200
    in_trash = path.read_bytes()
    # Or all of it was, in a copy that has a file besides, and stays.
    shown = raw.content == in_trash or (b"--b" in raw.content and b"--b" not in in_trash)
    done = _delete_forever(app_client, aid, "r@x")
    sync(app_client, aid)
    assert (done["messages"], done["skipped"]) == ((1, 0) if shown else (0, 1))
    assert path.exists() is not shown


@pytest.mark.parametrize(
    ("direct", "listed"),
    [
        (_mail("Release", _NEWS), _mail("[dev] Release", _NEWS + _FOOTER)),
        (_mail("Re: Release", _NEWS), _mail("Re: [dev] Release", _NEWS + _FOOTER)),
        (
            _mail("=?utf-8?q?S=C3=BCr=C3=BCm?=", _NEWS),
            _mail("=?utf-8?b?W2Rldl0gU8O8csO8bQ==?=", _NEWS + _FOOTER),
        ),
        (_mail("Call me", ""), _mail("[dev] Call me", "\r\n")),
        (  # a scan without a word
            _with_file("Scan", None, "application/pdf"),
            _with_file("[dev] Scan", None, "application/pdf"),
        ),
        (
            _with_file("Fwd", _NEWS, "message/rfc822", _FORWARDED.format("a")),
            _with_file("[dev] Fwd", _NEWS + _FOOTER, "message/rfc822", _FORWARDED.format("a")),
        ),
        (  # encoded anew on its way
            _with_file("Fwd", _NEWS, "message/rfc822", _INSIDE.format("8bit", "Yarın")),
            _with_file(
                "Fwd",
                _NEWS,
                "message/rfc822",
                _INSIDE.format("quoted-printable", "Yar=C4=B1n"),
            ),
        ),
        *[  # from two backups, one with CRLF
            (
                _with_file("Plan", _NEWS, kind, "BEGIN\r\nEND"),
                _with_file("[dev] Plan", _NEWS, kind, "BEGIN\r\nEND").replace(b"\r\n", b"\n"),
            )
            for kind in ("text/calendar", "application/pgp-signature")
        ],
        (
            _mail("A?ama", "").replace(b"?", b"\xfe"),
            _mail("[dev] A?ama", "").replace(b"?", b"\xfe"),
        ),
        (  # a company server's disclaimer
            _mail("Release", _html("<p>Out</p>"), more="Content-Type: text/html\r\n"),
            _mail(
                "Release", _html("<p>Out</p><p>-- <br>X</p>"), more="Content-Type: text/html\r\n"
            ),
        ),
        (  # as Mailman does on a list with another language
            _mail("Release", "Yeni sürüm\r\n", more="Content-Type: text/plain; charset=utf-8\r\n"),
            _mail(
                "[dev] Release",
                base64.encodebytes(("Yeni sürüm\r\n" + _FOOTER).encode("iso-8859-9")).decode(),
                more="Content-Type: text/plain; charset=iso-8859-9\r\n"
                "Content-Transfer-Encoding: base64\r\n",
            ),
        ),
        (
            _mail("Release", _NEWS),
            _mail(
                "[dev] Release",
                base64.encodebytes((_NEWS + _FOOTER).encode()).decode(),
                more="Content-Transfer-Encoding: base64\r\n",
            ),
        ),
        (
            _mail("Release", _NEWS),
            _mail(
                "[dev] Release",
                f"--b\r\n\r\n{_NEWS}\r\n--b\r\n\r\n{_FOOTER}\r\n--b--\r\n",
                more="Content-Type: multipart/mixed; boundary=b\r\n",
            ),
        ),
    ],
)
@pytest.mark.parametrize("trashed", ["inbox", "folder:Lists"])
@pytest.mark.parametrize("queued", [False, True])
def test_a_lists_copy_is_the_same_mail(
    app_client: TestClient,
    tmp_path: Path,
    direct: bytes,
    listed: bytes,
    trashed: str,
    queued: bool,
) -> None:
    """The one in Trash goes, also when the other opens, and also when it is
    pressed before the sync has moved it there: it said so, and it came back."""
    aid, svc = _archive(app_client)
    root = tmp_path / "e" / "TutaExport-2026-01-01"
    put(root / "Inbox" / "0.eml", direct)
    put(root / "Lists" / "1.eml", listed)
    assert importer.run_import(svc, tmp_path / "e").whole
    sync(app_client, aid)
    if queued:
        body = {"action": "trash", "message_ids": ["r@x"], "source": trashed}
        assert app_client.post(f"/api/accounts/{aid}/actions", json=body).status_code == 200
    else:
        _act(app_client, aid, "trash", "r@x", source=trashed)
    done = _delete_forever(app_client, aid, "r@x")
    assert (done["messages"], done["skipped"]) == (1, 0)
    sync(app_client, aid)
    [stays] = svc.nm.mail_dir.glob("*/cur/*")
    assert stays.parent.parent.name == ("Lists" if trashed == "inbox" else "INBOX")


@pytest.mark.parametrize("trashed", ["inbox", "folder:Bills"])
@pytest.mark.parametrize("same", [False, True])
def test_delete_forever_while_a_sync_moves_the_files(
    app_client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    trashed: str,
    same: bool,
) -> None:
    """The index did not know yet where they were, so that they were not
    compared. One mail filed twice is not held up by that."""
    aid, svc = _archive(app_client)
    root = tmp_path / "e" / "TutaExport-2026-01-01"
    put(root / "Inbox" / "0.eml", _mail("Order", "Order\r\n"))
    put(
        root / "Bills" / "1.eml", _mail(*(["Order", "Order\r\n"] if same else ["Bill", "Bill\r\n"]))
    )
    put(root / "Inbox" / "2.eml", eml("Last", "last@x"))
    assert importer.run_import(svc, tmp_path / "e").whole
    sync(app_client, aid)
    url = f"/api/accounts/{aid}/actions"
    for mid, source in (("r@x", trashed), ("last@x", "inbox")):
        body = {"action": "trash", "message_ids": [mid], "source": source}
        assert app_client.post(url, json=body).status_code == 200
    move = localstore.LocalClient.move
    said: list[dict[str, Any]] = []

    def moving(self: localstore.LocalClient, sources: list[str], mid: str, dest: str) -> str:
        if mid == "last@x":
            said.append(_delete_forever(app_client, aid, "r@x"))
        return move(self, sources, mid, dest)

    monkeypatch.setattr(localstore.LocalClient, "move", moving)
    sync(app_client, aid)
    monkeypatch.undo()
    sync(app_client, aid)
    [done] = said
    assert (done["messages"], done["skipped"]) == ((1, 0) if same else (0, 1))
    left = [p for p in svc.nm.mail_dir.glob("*/cur/*") if b"<r@x>" in p.read_bytes()]
    assert len(left) == (1 if same else 2)


@pytest.mark.parametrize("newer", ["Inbox", "Bills"])
@pytest.mark.parametrize("order", [("inbox", "folder:Bills"), ("folder:Bills", "inbox")])
def test_a_scan_trashed_while_a_sync_runs_is_listed_as_it_opens(
    app_client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    newer: str,
    order: tuple[str, str],
) -> None:
    """Only the dates of the two differ. The changes came after the sync had
    looked at what was queued; the list went on showing the other one's date,
    and nothing noticed when that was deleted."""
    aid, svc = _archive(app_client)
    root = tmp_path / "e" / "TutaExport-2026-01-01"
    for folder in ("Inbox", "Bills"):
        raw = eml("Scan", "scan@nas").replace(b"1 Jan", b"20 Jan" if folder == newer else b"10 Jan")
        put(root / folder / "0.eml", raw + b"%s\r\n" % folder.encode())
    put(root / "Inbox" / "x.eml", eml("x", "x@x"))
    assert importer.run_import(svc, tmp_path / "e").whole
    sync(app_client, aid)
    move, url = localstore.LocalClient.move, f"/api/accounts/{aid}"

    def meanwhile(self: localstore.LocalClient, sources: list[str], mid: str, dest: str) -> str:
        if mid == "x@x":
            for source in order:
                body = {"action": "trash", "message_ids": ["scan@nas"], "source": source}
                assert app_client.post(f"{url}/actions", json=body).status_code == 200
        return move(self, sources, mid, dest)

    monkeypatch.setattr(localstore.LocalClient, "move", meanwhile)
    _act(app_client, aid, "trash", "x@x", source="inbox")
    sync(app_client, aid)
    rows = app_client.get(f"{url}/threads", params={"q": "in:trash"}).json()["threads"]
    [listed] = [r["timestamp"] for r in rows if r["subject"] == "Scan"]
    day = time.strftime("%d Jan", time.gmtime(listed)).encode()
    assert day in svc.raw_bytes("scan@nas")
    assert _delete_forever(app_client, aid)["messages"] == 1
    sync(app_client, aid)
    [left] = [
        p.read_bytes() for p in svc.nm.mail_dir.rglob("cur/*") if b"scan@nas" in p.read_bytes()
    ]
    assert day not in left


def test_an_archive_killed_while_its_index_is_made_still_opens(
    app_client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Half an index was taken for a whole one: notmuch could not open it, and
    neither a restart nor adding the account again helped."""

    new = Notmuch.new

    def killed(self: Notmuch, *a: Any, **k: Any) -> str:
        new(self)
        (self.mail_dir / ".notmuch" / "xapian" / "iamglass").write_bytes(b"half")
        raise SystemExit

    _, svc = _archive(app_client)
    put(tmp_path / "e" / "Inbox" / "0.eml", eml("A", "a@x"))
    shutil.rmtree(svc.nm.mail_dir, ignore_errors=True)  # as before its first sync
    with monkeypatch.context() as m, pytest.raises(SystemExit):
        m.setattr(Notmuch, "new", killed)
        ensure_database(svc.nm)
    assert importer.run_import(svc, tmp_path / "e").whole
    assert _where(svc) == {"A": "INBOX"}
    assert not list(svc.nm.config_path.parent.glob("index-*"))


def test_a_file_name_that_is_taken_stops_no_change(app_client: TestClient) -> None:
    """An import was killed between storing a message and noting it, and stored
    it again after it had moved. Moving that one there stopped all the others."""
    aid, svc = _archive(app_client)
    mail = svc.nm.mail_dir
    localstore.deliver(mail, "Trash", eml("a", "a@x"), "S", "1")
    localstore.deliver(mail, "INBOX", eml("a", "a@x"), "F", "1")
    localstore.deliver(mail, "INBOX", eml("b", "b@x"), "", "2")
    svc.nm.new()
    ids = ["a@x", "b@x"]
    body = {"action": "trash", "message_ids": ids, "source": "inbox"}
    assert app_client.post(f"/api/accounts/{aid}/actions", json=body).json()["messages"] == 2
    sync(app_client, aid)
    assert sorted(p.parent.parent.name for p in mail.rglob("cur/*")) == ["Trash"] * 3
    body = {"action": "inbox", "message_ids": ids, "source": "trash", "named": ids}
    app_client.post(f"/api/accounts/{aid}/actions", json=body)
    sync(app_client, aid)  # back goes what was moved, not the copy that was there
    where = sorted(p.parent.parent.name for p in mail.rglob("cur/*"))
    assert where == ["INBOX", "INBOX", "Trash"]


def test_a_folder_with_a_very_long_path_does_not_stop_an_archive(
    app_client: TestClient, tmp_path: Path
) -> None:
    aid, svc = _archive(app_client)
    root = tmp_path / "e" / "TutaExport-2026-01-01"
    long = "/".join(["Çok uzun bir klasör adı, yıllar içinde büyüdü"] * 6)
    for i, tail in enumerate(("a", "b")):
        put(root / long / tail / "a.eml", eml(f"m{i}", f"m{i}@x"))
    for _ in range(2):
        report = importer.run_import(svc, tmp_path / "e")
        assert report.whole and sync(app_client, aid)["state"] == "idle"
    assert report.duplicates == 2
    first, second = _where(svc).values()
    assert first != second and svc.nm.count("*") == 2
    _act(app_client, aid, "trash", "m0@x", source=f"folder:{_where(svc)['m0']}")
    assert _where(svc)["m0"] == "Trash"


@pytest.mark.parametrize("header", ["From", "To", "Subject"])
def test_mail_that_nothing_could_show_is_not_called_in(tmp_path: Path, header: str) -> None:
    """notmuch passes over a file with no sender, recipient and subject."""
    svc = service(tmp_path)
    rest = b"Message-ID: <draft@x>\r\nDate: Mon, 1 Jan 2024 10:00:00 +0000\r\n\r\nDear all\r\n"
    path = tmp_path / "e" / "Drafts" / "a.eml"
    put(path, b"From: \r\nTo:\r\nSubject: \r\n" + rest)
    report = importer.run_import(svc, tmp_path / "e")
    assert (report.imported, report.skipped, report.whole) == (0, 1, False)
    assert "a.eml" in report.errors[0]
    put(path, f"{header}: x\r\n".encode() + rest)
    assert importer.run_import(svc, tmp_path / "e").whole
    assert svc.nm.count("id:draft@x", include_excluded=True) == 1


def test_labels_survive_moves_beside_an_import(
    app_client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """notmuch drops the labels of mail it finds gone, and moves made while the
    import indexed made it so."""
    aid, svc = _archive(app_client)
    n = 200
    for i in range(n):
        put(tmp_path / "a" / "Inbox" / f"{i}.eml", eml(f"keep{i}", f"keep{i}@x"))
    assert importer.run_import(svc, tmp_path / "a").whole
    sync(app_client, aid)
    svc.nm.tag("*", add=["Contracts"])
    for i in range(250):
        put(tmp_path / "b" / "Projects" / f"{i}.eml", eml(f"new{i}", f"new{i}@x"))
    monkeypatch.setattr(importer, "INDEX_EVERY", 50)
    monkeypatch.setattr(importer, "CHUNK", 50)
    reports: list[importer.Report] = []
    thread = threading.Thread(
        target=lambda: reports.append(importer.run_import(svc, tmp_path / "b"))
    )
    thread.start()
    turn = 0
    while thread.is_alive() or turn < 2:
        action, source = (("archive", "inbox"), ("inbox", "archive"))[turn % 2]
        body = {
            "action": action,
            "source": source,
            "message_ids": [f"keep{i}@x" for i in range(n)],
        }
        r = app_client.post(f"/api/accounts/{aid}/actions", json=body)
        assert r.status_code == 200, r.text
        assert sync(app_client, aid)["error"] == ""
        turn += 1
    thread.join()
    assert reports[0].whole, reports[0].to_dict()
    assert svc.nm.count("tag:Contracts", include_excluded=True) == n


def test_mail_without_id_and_date_is_not_vouched_for(tmp_path: Path) -> None:
    """1.5.0 said of such mail that it was there, whether it was or not."""
    raw = b"From: a@x\r\nSubject: bare\r\n\r\nbare\r\n"
    for folder in ("Inbox", "Work"):
        put(tmp_path / "e" / folder / "a.eml", raw)
    svc = service(tmp_path / "local")
    for imported in (2, 0):
        report = importer.run_import(svc, tmp_path / "e")
        assert (report.imported, report.whole) == (imported, True), report.to_dict()
    for path in svc.nm.mail_dir.rglob("cur/*"):
        path.unlink()
    svc.nm.new()
    report = importer.run_import(svc, tmp_path / "e")
    assert (report.imported, report.gone, report.whole) == (0, 2, False), report.to_dict()
    # From a mail server it comes back changed, and nothing finds it here.
    svc = service(tmp_path / "imap", local=False)
    for _ in range(2):  # the second time, both wait for upload
        assert importer.run_import(svc, tmp_path / "e").whole
    svc.store.execute("DELETE FROM pending_ops")
    report = importer.run_import(svc, tmp_path / "e")
    assert (report.gone, report.whole) == (0, False), report.to_dict()
    assert "cannot be told" in " ".join(report.errors)


def test_compressed_mail_in_several_parts_is_read_whole(tmp_path: Path) -> None:
    raw = eml("Long", "long@x") + b"the end\r\n"
    parts = gzip.compress(raw[:80]) + gzip.compress(raw[80:]) + b"\0" * 9
    whole = put(tmp_path / "a" / "cur" / "1700000000.M1.x:2,S", parts)
    assert importer.read_message(whole).raw.rstrip() == raw.rstrip()
    damaged = put(tmp_path / "b" / "cur" / "1700000000.M1.x:2,S", gzip.compress(raw) + b"rest")
    with pytest.raises(importer.NotMail, match="damaged"):
        importer.read_message(damaged)


def test_a_sync_waits_for_an_import_that_stands_still_and_can_be_given_up(
    app_client: TestClient,
) -> None:
    """Ctrl-Z in the terminal of ``metomail import``: the page says what the
    sync waits for, what was asked is done after, and the archive can go."""
    aid, svc = _archive(app_client)
    localstore.deliver(svc.nm.mail_dir, "INBOX", eml("one", "one@x"))
    sync(app_client, aid)
    worker = app_client.app.state.ctx.engine.get(aid)  # type: ignore[attr-defined]

    def waiting() -> threading.Thread:
        thread = threading.Thread(target=sync, args=(app_client, aid))
        thread.start()
        until = time.monotonic() + 10
        while worker.status.phase != "waiting" and time.monotonic() < until:
            time.sleep(0.02)
        assert worker.status.phase == "waiting"
        return thread

    body = {"action": "archive", "message_ids": ["one@x"], "source": "inbox"}
    with localstore.own_files(svc.accounts.dir(aid), lambda: False):
        assert app_client.post(f"/api/accounts/{aid}/actions", json=body).status_code == 200
        thread = waiting()
        assert _where(svc) == {"one": "INBOX"}
    thread.join(10)
    assert not thread.is_alive() and _where(svc) == {"one": "Archive"}
    with localstore.own_files(svc.accounts.dir(aid), lambda: False):
        thread = waiting()
        start = time.monotonic()
        assert app_client.delete(f"/api/accounts/{aid}").status_code == 200
        thread.join(10)
        assert not thread.is_alive() and time.monotonic() - start < 5


@pytest.mark.parametrize("damage", ["subject", "nested", "file name", "boundary"])
def test_damaged_mail_does_not_keep_the_rest_in_trash(
    app_client: TestClient, tmp_path: Path, damage: str
) -> None:
    """An error of the mail parser ended "Delete forever" for all selected."""
    aid, svc = _archive(app_client)
    root = tmp_path / "e" / "TutaExport-2026-01-01"
    subject = "=?utf-8?B?w5ZuZW1saTogWcSxbGwgc?=" if damage == "subject" else "Deep"
    deep, more = _NEWS, ""
    if damage == "nested":
        more = "Content-Type: multipart/mixed; boundary=b0\r\n"
        deep = "".join(
            f"--b{i}\r\nContent-Type: multipart/mixed; boundary=b{i + 1}\r\n\r\n"
            for i in range(3000)
        )
    elif damage == "file name":
        more = (
            "Content-Type: text/csv\r\nContent-Disposition: attachment; filename*=idna''a.csv\r\n"
        )
    elif damage == "boundary":
        more = "Content-Type: multipart/mixed; boundary*=idna''b\r\n"
    put(root / "Inbox" / "0.eml", _mail(subject, deep, more=more))
    put(root / "Lists" / "1.eml", _mail(subject, deep + _FOOTER, more=more))
    put(root / "Inbox" / "2.eml", eml("Healthy", "ok@x"))
    assert importer.run_import(svc, tmp_path / "e").whole
    sync(app_client, aid)
    url = f"/api/accounts/{aid}/actions"
    body = {"action": "trash", "message_ids": ["r@x", "ok@x"], "source": "inbox"}
    assert app_client.post(url, json=body).status_code == 200
    sync(app_client, aid)
    r = app_client.post(url, json={**body, "action": "delete_forever", "source": "trash"})
    assert r.status_code == 200, r.text
    sync(app_client, aid)
    assert not [p for p in svc.nm.mail_dir.glob("*/cur/*") if b"<ok@x>" in p.read_bytes()]
