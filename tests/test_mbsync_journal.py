"""What is cut off a broken mbsync journal, and what is left alone. That mbsync
then recovers is in tests/integration/test_interrupted_sync.py."""

from __future__ import annotations

import logging
import subprocess
import sys
from pathlib import Path

import pytest

from metomail import mbsync
from metomail.mbsync_journal import JOURNAL, LOCK, mend

STATE = b"FarUidValidity 1\nNearUidValidity 1\nMaxPulledUid 4\n\n1 1 S\n3 2 \n"
WHOLE = b"5\n+ 4 0\n# 4 0 0123456789ab\n"


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    folder = tmp_path / "Work" / "2024"
    for sub in ("cur", "new", "tmp"):
        (folder / sub).mkdir(parents=True)
    (folder / mbsync.STATE).write_bytes(STATE)
    return folder


def _after(folder: Path, journal: bytes) -> tuple[bytes, bool]:
    """The journal after mending, and whether it was left alone."""
    (folder / JOURNAL).write_bytes(journal)
    left: set[Path] = set()
    mend(folder.parent.parent, left)
    return (folder / JOURNAL).read_bytes(), bool(left)


def _store(folder: Path, uid: int, mark: str) -> None:
    (folder / "new" / f"1.x,U={uid}:2,").write_text(f"Subject: a\nX-TUID: {mark}\n\nX-TUID: no\n")


@pytest.mark.parametrize("end", [b"\0", b"\0" * 5000, b"> 4 0", b"> 4 0\0\0\0", b"> \0 4\0"])
def test_nuls_and_an_unfinished_line_go_and_nothing_else(folder: Path, end: bytes) -> None:
    assert _after(folder, WHOLE + end) == (WHOLE, False)
    assert (folder / mbsync.STATE).read_bytes() == STATE


@pytest.mark.parametrize("journal", [b"", WHOLE, b"5\nnonsense\n", b"5\n\0\0\n> 4 0 5\n"])
def test_a_journal_that_does_not_end_in_them_is_not_touched(folder: Path, journal: bytes) -> None:
    assert _after(folder, journal) == (journal, False)
    assert not (folder / LOCK).exists()


def test_nuls_before_its_end_are_not_ours_to_judge(folder: Path) -> None:
    journal = b"5\n\0\0\n> 4 0 5\n\0"
    assert _after(folder, journal) == (journal, True)


def test_a_header_that_never_got_to_the_disk_goes_too(folder: Path) -> None:
    assert _after(folder, b"\0\0") == (b"", False)
    (folder / mbsync.STATE).unlink()  # nor did the folder ever sync
    assert _after(folder, b"5") == (b"", False)


def test_it_is_left_alone_when_a_message_here_would_come_twice(folder: Path) -> None:
    _store(folder, 2, "before")  # in the state
    _store(folder, 3, "0123456789ab")  # its mark is in the journal
    assert _after(folder, WHOLE + b"\0") == (WHOLE, False)
    _store(folder, 4, "lost")
    assert _after(folder, WHOLE + b"\0") == (WHOLE + b"\0", True)
    # Once the journal says where it belongs, it is known.
    known = WHOLE + b"> 4 0 4\n"
    assert _after(folder, known + b"\0") == (known, False)


@pytest.mark.parametrize(
    ("version", "rest", "left"),
    [
        (b"4", b"", True),  # isync 1.4: the mark may have been lost, and the message sent
        (b"4", b"# 0 9 0123456789ab\n", False),
        (b"5", b"", False),  # isync 1.5: no mark on disk, so nothing was sent
    ],
)
def test_it_is_left_alone_when_a_message_would_be_uploaded_twice(
    folder: Path, version: bytes, rest: bytes, left: bool
) -> None:
    journal = version + b"\n+ 0 9\n" + rest
    assert _after(folder, journal + b"\0") == (journal + b"\0" * left, left)


def test_it_keeps_out_while_another_mbsync_has_the_folder(folder: Path) -> None:
    code = (
        "import fcntl, sys; f = open(sys.argv[1], 'w'); fcntl.lockf(f, fcntl.LOCK_EX); "
        "print('locked', flush=True); sys.stdin.read()"
    )
    with subprocess.Popen(
        [sys.executable, "-c", code, str(folder / LOCK)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as other:
        assert other.stdout and other.stdout.readline() == "locked\n"
        assert _after(folder, WHOLE + b"\0") == (WHOLE + b"\0", True)
        other.communicate("")
    assert _after(folder, WHOLE + b"\0") == (WHOLE, False)


def test_the_log_says_once_that_a_journal_is_left_alone(
    folder: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (folder / JOURNAL).write_bytes(b"5\n\0\n\0")
    left: set[Path] = set()
    with caplog.at_level(logging.WARNING, "metomail.mbsync"):
        mend(folder.parent.parent, left)
        mend(folder.parent.parent, left)
    assert caplog.text.count("left as it is") == 1


def test_the_folder_whose_sync_state_an_error_names(folder: Path) -> None:
    mail_dir = folder.parent.parent
    for line, expected in (
        (f"Error: incomplete journal entry at {folder}/.mbsyncstate.journal:12", "Work/2024"),
        (f"Error: incomplete sync state entry at {folder}/.mbsyncstate:3", "Work/2024"),
        (f"Error: incomplete journal header in {mail_dir}/Gone/.mbsyncstate.journal", None),
        ("Error: channel a: near side box Work/2024 cannot be opened anymore.", "Work/2024"),
        ("Error: channel a: near side box Elsewhere cannot be opened anymore.", None),
        ("Socket error: secure read: timeout", None),
    ):
        assert mbsync.refused_folder(line, mail_dir) == expected, line
