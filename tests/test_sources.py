"""Finding the mail in an export or a backup (metomail.sources): whatever its
layout, every folder is found under its name, or said to be left out."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from metomail import sources
from metomail.imap import encode_mutf7
from metomail.sources import scan

OLD = "1700000000.M1P1.old:2,S"


def put(path: Path, raw: bytes = b"From: a@x\n\nx\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return path


def box(root: Path, *folders: str, name: str = OLD, empty: bool = True) -> Path:
    """Maildir folders under ``root`` ('' for root itself), one message each."""
    for folder in folders:
        put(root / folder / "cur" / name)
        if empty:
            (root / folder / "new").mkdir()
    return root


def names(root: Path) -> set[str]:
    return {f.name for f in scan(root).folders}


# --- one mailbox --------------------------------------------------------------------


@pytest.mark.parametrize(
    "where", ["", "Maildir", "alice", "var/vmail/example.com/alice/Maildir", "home/alice/.maildir"]
)
def test_a_mailbox_is_found_whole_at_any_depth(tmp_path: Path, where: str) -> None:
    box(tmp_path / where, "", ".Sent", ".Work.2024", ".INBOX.Lists")
    source = scan(tmp_path)
    assert {f.name for f in source.folders} == {"inbox", "sent", "Work/2024", "Lists"}
    assert (source.inside, source.messages, source.complete) == (where, 4, True)


@pytest.mark.parametrize("beside", ["@eaDir/x", "lost+found", ".cache/x", ".notmuch/xapian"])
def test_what_a_nas_or_desktop_leaves_beside_a_mailbox_does_not_hide_it(
    tmp_path: Path, beside: str
) -> None:
    box(tmp_path / "Maildir", "", ".Sent", ".Work")
    put(tmp_path / beside / "file")
    assert names(tmp_path) == {"inbox", "sent", "Work"}


def test_folders_in_folders_with_the_inbox_on_top(tmp_path: Path) -> None:
    box(tmp_path / "a" / "mail", "", "Sent", "Work", "Work/2024")
    assert names(tmp_path / "a") == {"inbox", "sent", "Work", "Work/2024"}
    # Without a folder that tells, it may as well be a folder with one inside.
    box(tmp_path / "b" / "Work", "", "2024")
    assert names(tmp_path / "b") == {"Work", "Work/2024"}


def test_a_lone_folder_keeps_its_name(tmp_path: Path) -> None:
    box(tmp_path / "md", "Work")
    put(tmp_path / "eml" / "Projects" / "a.eml")
    put(tmp_path / "tuta" / "TutaExport-2026-12-21" / "Kunden" / "a.eml")
    assert names(tmp_path / "md") == {"Work"}
    assert names(tmp_path / "eml") == {"Projects"}
    assert names(tmp_path / "tuta") == {"Kunden"}


def test_a_folder_with_a_sent_of_its_own_is_no_mailbox(tmp_path: Path) -> None:
    box(tmp_path / "mail", "INBOX", "Sent", "Work", "Work/Sent")
    assert names(tmp_path) == {"inbox", "sent", "Work", "Work/Sent"}


def test_the_trees_of_other_programs(tmp_path: Path) -> None:
    # mbsync, SubFolders Legacy: Work/A holds no mail itself.
    legacy = box(tmp_path / "legacy", "INBOX", "Sent", "Work", "Work/.A/.B", "Lists/.dev")
    assert names(legacy) == {"inbox", "sent", "Work", "Work/A/B", "Lists/dev"}
    # KMail keeps the folders inside "Work" in ".Work.directory".
    kmail = box(tmp_path / "local-mail", "inbox", "Work", ".Work.directory/Projects", "sent-mail")
    assert names(kmail) == {"inbox", "Work", "Work/Projects", "sent-mail"}
    # Thunderbird: no "new", and subfolders in "Work.sbd".
    bird = tmp_path / "bird"
    for folder in ("Inbox", "Work", "Work.sbd/Projects"):
        put(bird / folder / "cur" / "1700000000123.eml")
        (bird / folder / "tmp").mkdir()
    assert names(bird) == {"inbox", "Work", "Work/Projects"}
    # A mailbox in a hidden directory.
    box(tmp_path / "home" / ".mail" / "acc", "INBOX", "Sent")
    assert names(tmp_path / "home") == {"inbox", "sent"}


def test_what_servers_put_above_every_folder_is_no_part_of_the_name(tmp_path: Path) -> None:
    gmail = box(
        tmp_path / "gmail", "INBOX", "Work", "[Gmail]/Sent Mail", "[Gmail]/Spam", "[Gmail]/All Mail"
    )
    assert names(gmail) == {"inbox", "Work", "sent", "spam", "archive"}
    dotted = box(tmp_path / "offlineimap", "INBOX", "INBOX.Sent", "INBOX.Work.2024")
    assert names(dotted) == {"inbox", "sent", "Work/2024"}
    nested = box(tmp_path / "courier", "INBOX", "INBOX/Trash", "INBOX/Work")
    assert names(nested) == {"inbox", "trash", "Work"}
    bird = box(tmp_path / "bird", "INBOX", "Work", "[Gmail].sbd/Sent Mail", "[Gmail].sbd/Trash")
    assert names(bird) == {"inbox", "Work", "sent", "trash"}


@pytest.mark.skipif(not shutil.which("mbsync"), reason="needs mbsync")
@pytest.mark.parametrize("style", ["Verbatim", "Maildir++"])
def test_what_mbsync_really_writes_is_read_whole(tmp_path: Path, style: str) -> None:
    far = tmp_path / "far"
    for i, folder in enumerate(("INBOX", "Sent", "Work", "Work/A/B")):
        put(far / folder / "cur" / f"170000000{i}.M1P1.old:2,S")
        for sub in ("new", "tmp"):
            (far / folder / sub).mkdir()
    near = tmp_path / "near"
    near.mkdir()
    # Maildir++ keeps every folder in the inbox's own directory.
    verbatim = f"Path {near}/\nInbox {near}/INBOX"
    place = verbatim if style == "Verbatim" else f"Inbox {near}/Maildir"
    (tmp_path / "rc").write_text(
        f"MaildirStore far\nPath {far}/\nInbox {far}/INBOX\nSubFolders Verbatim\n\n"
        f"MaildirStore near\n{place}\nSubFolders {style}\n\n"
        "Channel all\nFar :far:\nNear :near:\nPatterns *\nCreate Near\nSyncState *\n"
    )
    done = subprocess.run(
        ["mbsync", "-c", str(tmp_path / "rc"), "all"], capture_output=True, text=True
    )
    assert done.returncode == 0, done.stderr
    assert names(near) == {"inbox", "sent", "Work", "Work/A/B"}


# --- several mailboxes ----------------------------------------------------------------


def test_several_mailboxes_stay_apart(tmp_path: Path) -> None:
    vmail = tmp_path / "var" / "vmail" / "example.com"
    box(vmail / "alice" / "Maildir", "", ".Sent")
    # Users called like a role: their mail is not the account's spam or trash.
    for user in ("bob", "spam", "trash", "inbox"):
        box(vmail / user, "", ".Sent")
    # One that only receives has no "Sent" to tell it from a folder.
    box(vmail / "junk", "")
    source = scan(tmp_path)
    users = ("alice", "bob", "spam", "trash", "inbox_")
    assert {f.name for f in source.folders} == {"junk", *users, *(f"{u}/Sent" for u in users)}
    assert all(f.role is None for f in source.folders)
    assert source.inside == "var/vmail/example.com"


def test_users_with_folders_in_folders_stay_apart(tmp_path: Path) -> None:
    for user in ("alice", "bob", "spam"):  # Dovecot's LAYOUT=fs
        box(tmp_path / "example.com" / user, "", "Sent")
    box(tmp_path / "example.com" / "trash", "")
    source = scan(tmp_path)
    users = ("alice", "bob", "spam")
    assert {f.name for f in source.folders} == {"trash", *users, *(f"{u}/Sent" for u in users)}
    assert all(f.role is None for f in source.folders)


@pytest.mark.parametrize("inbox", ["inbox", "Posteingang"])
def test_old_accounts_filed_as_folders_are_folders(tmp_path: Path, inbox: str) -> None:
    sent, trash = ("Gesendet", "Papierkorb") if inbox == "Posteingang" else ("Sent", "Trash")
    box(tmp_path, inbox, sent, trash, "Firma", f"Firma/{sent}", "Alt", f"Alt/{sent}")
    own = {"Firma", f"Firma/{sent}", "Alt", f"Alt/{sent}"}
    assert names(tmp_path) == {"inbox", "sent", "trash"} | own


def test_a_mailbox_with_others_inside_is_one_of_several(tmp_path: Path) -> None:
    # cPanel: the system account's own mail lies above everybody else's.
    root = box(tmp_path / "mail", "", ".Sent", ".Trash")
    for user in ("alice", "bob"):
        box(root / "example.com" / user, "", ".Sent")
    expected = {"mail", "mail/Sent", "mail/Trash"} | {
        f"example.com/{u}{s}" for u in ("alice", "bob") for s in ("", "/Sent")
    }
    assert names(root) == expected
    assert all(f.role is None for f in scan(root).folders)


def test_an_older_copy_beside_a_mailbox_keeps_it_apart(tmp_path: Path) -> None:
    box(tmp_path / "alice" / "Maildir", "", ".Sent")
    box(tmp_path / "alice" / "Maildir.old", "", ".Sent")
    assert names(tmp_path) == {"Maildir", "Maildir/Sent", "Maildir.old", "Maildir.old/Sent"}


def test_exports_of_two_people_stay_apart(tmp_path: Path) -> None:
    for who in ("ada", "bob"):
        for folder in ("Inbox", "Sent"):
            put(tmp_path / who / "TutaExport-2026-01-01" / folder / "a.eml")
    assert names(tmp_path) == {"ada/Inbox", "ada/Sent", "bob/Inbox", "bob/Sent"}
    # Also when one of them renamed the folder.
    (tmp_path / "bob" / "TutaExport-2026-01-01").rename(tmp_path / "bob" / "mail")
    assert names(tmp_path) == {"ada/Inbox", "ada/Sent", "bob/mail/Inbox", "bob/mail/Sent"}
    # Side by side they are one person's, and overlap.
    put(tmp_path / "ada" / "TutaExport-2026-12-01" / "Inbox" / "b.eml")
    assert names(tmp_path / "ada") == {"inbox", "sent"}


# --- what is left out is said -----------------------------------------------------------


def check_unreadable(tmp_path: Path) -> None:
    box(tmp_path / "home" / "alice" / "Maildir", "", ".Private", ".Work")
    box(tmp_path / "home" / "bob" / "Maildir", "")
    closed = [
        tmp_path / "home" / "alice" / "Maildir" / ".Private",
        tmp_path / "home" / "alice" / "Maildir" / ".Work" / "cur",
        tmp_path / "home" / "bob",
    ]
    for path in closed:
        path.chmod(0)
    try:
        source = scan(tmp_path)
    finally:
        for path in closed:
            path.chmod(0o700)
    assert not source.complete and source.to_dict()["complete"] is False
    [note] = source.left.notes()
    assert "NOT READ" in note
    for name in ("alice/Maildir/.Private", "alice/Maildir/.Work/cur", "home/bob"):
        assert name in note


def test_folders_that_cannot_be_read_are_named(tmp_path: Path) -> None:
    if os.geteuid() != 0:
        check_unreadable(tmp_path)
        return
    # Root reads everything (the tests' container): look as another user.
    base = Path("/tmp") / f"unreadable-{os.getpid()}"
    base.mkdir(mode=0o755)
    os.chown(base, 1000, 1000)
    script = (
        "import sys; from pathlib import Path; from tests.test_sources import check_unreadable; "
        f"check_unreadable(Path({str(base)!r}))"
    )
    try:
        done = subprocess.run(
            [shutil.which("python3") or "python3", "-c", script],
            user=1000,
            group=1000,
            capture_output=True,
            text=True,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "HOME": str(base)},
        )
    finally:
        shutil.rmtree(base)
    assert done.returncode == 0, done.stderr


def test_what_is_not_read_is_said(tmp_path: Path) -> None:
    root = box(tmp_path / "Maildir", "", ".Sent")
    (root / ".Linked").symlink_to(root / ".Sent")
    (root / "cur" / "1700000009.M1P1.old:2,S").symlink_to(tmp_path / "elsewhere")
    box(tmp_path.joinpath(*(f"d{i}" for i in range(sources.MAX_DEPTH + 2))), "")
    put(tmp_path / "saved" / "a.eml")
    # Not known to be anything else, so named: they may be mail.
    put(tmp_path / "Mail" / "archive.mbox")
    put(root / "archive-2010.mbox")
    put(root / "tmp" / "1700000005.M1P1.old")
    put(root / "courierimapkeywords" / ":list")
    for known in ("dovecot-uidlist", "dovecot.index.log", "subscriptions", "maildirsize"):
        put(root / known)
    box(tmp_path / ".snapshot" / "daily", "")
    source = scan(tmp_path)
    assert source.to_dict()["notes"] == [
        f"Not read, nested more than {sources.MAX_DEPTH} deep: 1 folders",
        "Not read, .eml files beside a Maildir: 1 (import their folder on its own)",
        "Not read, neither .eml nor a Maildir's mail: 3 files",
        "Not looked into: .snapshot",
        "Not followed: 2 symbolic links",
    ]
    assert not source.complete


def test_a_kind_named_by_hand_says_what_it_leaves(tmp_path: Path) -> None:
    put(tmp_path / "TutaExport-2026-01-01" / "Inbox" / "a.eml")
    box(tmp_path / "Maildir", "", ".Sent")
    source = scan(tmp_path, "tuta")
    assert source.messages == 1
    assert source.left.notes() == ["Not read, neither .eml nor a Maildir's mail: 2 files"]
    assert not source.complete


# --- Maildirs that are not quite ----------------------------------------------------------


@pytest.mark.parametrize(
    "file",
    [
        "cur/1700000000.M1P1.old:2,S",
        "cur/1700000137.M1P1.old",
        "cur/1700000000.M1P1.old_2,S",
        "new/1700000002.M1P1.old",
        "new/1700000023_0.1.host,U=1,FMD5=a:2,",
    ],
)
def test_a_maildir_that_lost_its_empty_directories_is_still_read(tmp_path: Path, file: str) -> None:
    box(tmp_path / "Maildir", "", ".Sent", empty=False)
    put(tmp_path / "Maildir" / ".Lists" / file)
    assert names(tmp_path) == {"inbox", "sent", "Lists"}


@pytest.mark.parametrize("folder", [".Git", ".Cache", ".notmuch", ".Trash"])
def test_a_folder_called_like_a_hidden_directory_is_a_folder(tmp_path: Path, folder: str) -> None:
    box(tmp_path / "Maildir", "", ".Sent", folder)
    source = scan(tmp_path)
    assert (source.messages, source.complete) == (3, True)
    # And below a container that holds no mail itself (mbsync Legacy).
    box(tmp_path / "legacy", "INBOX", "Sent", "Work/.git/.hooks")
    assert "Work/git/hooks" in names(tmp_path / "legacy")


def test_exported_mail_filed_into_a_maildir_by_hand_is_mail_of_it(tmp_path: Path) -> None:
    box(tmp_path / "Maildir", "", ".Sent")
    put(tmp_path / "Maildir" / "cur" / "2025-04-21-14h44m37s-OON9Wsq--3-9-Hello.eml")
    put(tmp_path / "Maildir" / "cur" / "cur" / "1700000007.M1P1.old:2,S")  # cp -r, twice
    source = scan(tmp_path)
    assert {f.name: len(f.files) for f in source.folders} == {"inbox": 3, "sent": 1}
    assert source.complete


def test_an_unused_mail_program_changes_nothing(tmp_path: Path) -> None:
    """Evolution makes an empty mailbox in every home directory."""
    unused = tmp_path / ".local" / "share" / "evolution" / "mail" / "local"
    for folder in ("", ".Sent", ".Drafts"):
        for sub in ("cur", "new", "tmp"):
            (unused / folder / sub).mkdir(parents=True)
    put(tmp_path / "TutaExport-2026-12-21" / "Inbox" / "a.eml")
    assert (scan(tmp_path).kind, names(tmp_path)) == ("tuta", {"inbox"})
    shutil.rmtree(tmp_path / "TutaExport-2026-12-21")
    box(tmp_path / "Maildir", "", ".Sent", ".Work")
    assert names(tmp_path) == {"inbox", "sent", "Work"}


def test_a_kept_folder_keeps_its_path(tmp_path: Path) -> None:
    """What metomail.outbox keeps: an empty INBOX shows where names begin."""
    for sub in ("cur", "new"):
        (tmp_path / "INBOX" / sub).mkdir(parents=True)
    box(tmp_path, "Kunden/ACME/2024", empty=False)
    assert names(tmp_path) == {"Kunden/ACME/2024"}


def test_flags_are_read_wherever_the_file_is(tmp_path: Path) -> None:
    put(tmp_path / "INBOX" / "new" / "1700000023_0.1.h,U=1,FMD5=a:2,FS")
    put(tmp_path / "INBOX" / "cur" / "1700000024_0.1.h,U=2,FMD5=a:2,RST")
    [inbox] = scan(tmp_path).folders
    # Unread, as it is in new/; "trashed" is never imported.
    assert sorted(flags for _, flags in inbox.files) == ["F", "RS"]


def test_an_export_with_folders_named_as_in_a_maildir_stays_an_export(tmp_path: Path) -> None:
    export = tmp_path / "TutaExport-2026-01-01"
    for folder in ("Inbox", "new", "tmp", "cur"):
        put(export / folder / "2025-04-21-14h44m37s-OON9Wsq--3-9-Hello.eml")
    assert names(tmp_path) == {"inbox", "_new", "_tmp", "_cur"}
    export.rename(tmp_path / "renamed")
    assert names(tmp_path) == {"inbox", "_new", "_tmp", "_cur"}


# --- names ----------------------------------------------------------------------------


def test_long_names_fit_on_disk_and_stay_apart() -> None:
    long = "ö" * 110
    cut = sources.clean_part(long)
    assert len(encode_mutf7(cut)) <= sources.MAX_ENCODED < 255
    assert cut.startswith("öööö") and cut == sources.clean_part(long)
    assert cut != sources.clean_part(long + "b")
    assert len(sources.clean_part("収" * 110).encode()) <= sources.MAX_ENCODED
    assert sources.clean_part("Kısa ad") == "Kısa ad"
    # So do names that differ in a byte that is no text.
    one, other = (sources.clean_part(os.fsdecode(raw)) for raw in (b"M\xfcller", b"M\xf6ller"))
    assert one != other and one.startswith("M_ller~")


def test_names_for_reports_carry_nothing_that_acts() -> None:
    assert sources.shown("a\x1b[31mb\n\u202egpj") == "a\ufffd[31mb\ufffd\ufffdgpj"


@pytest.mark.parametrize(
    ("name", "role"),
    [
        ("Skickat", "sent"),
        ("Kladder", "drafts"),
        ("Lixeira", "trash"),
        ("Posteingang", "inbox"),
        ("İSTENMEYEN", "spam"),
        ("收件箱", "inbox"),
        ("Arkiv", "archive"),
        ("Projects", None),
    ],
)
def test_role_names_in_many_languages(name: str, role: str | None) -> None:
    assert sources.role_for(name) == role


def test_sources_that_look_the_same_can_both_be_picked(tmp_path: Path) -> None:
    try:
        for raw, folder in ((b"Gesch\xe4ft", "A"), (b"Gesch\xf6ft", "B")):
            put(tmp_path / os.fsdecode(raw) / folder / "a.eml")
    except OSError:
        pytest.skip("this file system takes only UTF-8 names")
    put(tmp_path / "Tuta\\Export" / "C" / "a.eml")
    listed = {s["name"]: s["folders"][0]["folder"] for s in sources.list_sources(tmp_path)}
    assert sorted(listed.values()) == ["A", "B", "C"]
    for name, folder in listed.items():
        assert names(sources.resolve_source(tmp_path, name)) == {folder}


def test_five_thousand_folders_are_read_in_seconds(tmp_path: Path) -> None:
    for i in range(5000):
        cur = tmp_path / f"u{i % 100}" / f".F{i}" / "cur"
        cur.mkdir(parents=True)
        (cur / OLD).touch()
        (tmp_path / f"u{i}" / ".Sent" / "cur").mkdir(parents=True)
        (tmp_path / f"u{i}" / ".Sent" / "cur" / OLD).touch()
    start = time.monotonic()
    assert len(scan(tmp_path).folders) == 10000
    assert time.monotonic() - start < 10


def test_a_source_that_cannot_be_reached_is_an_answer(tmp_path: Path) -> None:
    with pytest.raises(sources.ImportError_, match="cannot be read: No such file"):
        scan(tmp_path / "gone")
