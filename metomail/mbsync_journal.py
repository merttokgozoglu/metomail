"""Mending mbsync's journal after a crash.

mbsync notes every step of a sync in the folder's ``.mbsyncstate.journal``, and
goes on from there after a crash. A power loss can leave NUL bytes or half a
line at its end. mbsync then refuses the folder with every sync, for good
("incomplete journal entry"): a Spam folder stood still for five months.

Such an end says nothing, and without it mbsync recovers. What matters is what
else the crash took. Before it stores a message, mbsync marks it (``X-TUID``)
and notes the mark ("#"); by that it knows the message again, here or on the
server. Was the note lost and the message not, it is stored a second time
(every step of a sync cut short, isync 1.5.1 and 1.4.4, 2027-01-01). isync 1.5
has the notes on disk before the first message goes anywhere. 1.4 does not: its
journal is left alone when a message may be there that it does not know.
"""

from __future__ import annotations

import fcntl
import logging
import os
import re
from pathlib import Path

from metomail.mbsync import STATE

log = logging.getLogger("metomail.mbsync")

JOURNAL = STATE + ".journal"
LOCK = STATE + ".lock"  # a POSIX lock, mbsync's own while it is in the folder
NOTES_FIRST = b"5"  # the journal's version in isync 1.5, its first line

_UID = re.compile(rb",U=(\d+)")


def mend(mail_dir: Path, left_alone: set[Path]) -> None:
    """Cut off what a crash left at the end of the journals in an account's
    folders. Nothing else in them is changed, and a journal that is broken in
    another way is mbsync's to report.

    The caller holds the account's sync lock and runs no mbsync. ``left_alone``
    are the journals it has been told of, so that the log says it once.
    """
    for name, folders, files in os.walk(mail_dir):
        folders[:] = [f for f in folders if f not in ("cur", "new", "tmp", ".notmuch")]
        if JOURNAL not in files:
            continue
        journal = Path(name, JOURNAL)
        try:
            why = _mend(journal)
        except OSError as exc:
            why = str(exc)
        if not why:
            left_alone.discard(journal)
        elif journal not in left_alone:
            left_alone.add(journal)
            log.warning("%s was cut short by a crash, and is left as it is: %s", journal, why)


def _end(data: bytes) -> int:
    """Where the last whole line of a journal ends."""
    return data.rstrip(b"\0").rfind(b"\n") + 1


def _mend(journal: Path) -> str:
    """Why the journal is left as it is, though its end is broken; or ""."""
    data = journal.read_bytes()
    if _end(data) == len(data):
        return ""
    with open(journal.with_name(LOCK), "ab") as lock:
        try:
            # An mbsync that outlived a killed server may still be at work.
            fcntl.lockf(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            return f"another mbsync has the folder ({exc})"
        with open(journal, "r+b") as f:
            data = f.read()
            end = _end(data)
            if b"\0" in data[:end]:
                return "it has NUL bytes elsewhere too"
            if why := _doubles(journal.parent, data[:end].splitlines()):
                return why
            f.truncate(end)
            os.fsync(f.fileno())
    cut = data[end:]
    log.warning(
        "%s was cut short by a crash: removed its last %d bytes (%r), so that mbsync can recover",
        journal,
        len(cut),
        cut[:80],
    )
    return ""


def _doubles(folder: Path, kept: list[bytes]) -> str:
    """Why mbsync, going on from these lines, could store a message twice; or ""."""
    here: set[bytes] = set()  # the UIDs here that mbsync knows
    going_up: set[bytes] = set()  # those of messages to upload, without a mark
    marks: set[bytes] = set()
    state = folder / STATE
    # "<far UID> <near UID> <flags>"; 0 where the message is not yet.
    pairs = [line.split() for line in state.read_bytes().splitlines()] if state.exists() else []
    pairs += [line.split()[1:] for line in kept if line.startswith(b"+ ")]
    for pair in pairs:
        if len(pair) >= 2 and pair[0].isdigit() and pair[1].isdigit():
            here.add(pair[1])
            if pair[0] == b"0":
                going_up.add(pair[1])
    for line in kept:
        match line.split():
            case [b"#", _, near, mark]:
                marks.add(mark)
                going_up.discard(near)
            case [b">", _, _, near]:
                here.add(near)
    if kept and kept[0] != NOTES_FIRST and going_up:
        return "a message may be on the server already, and would be uploaded again"
    for sub in (b"cur", b"new"):
        with os.scandir(os.path.join(os.fsencode(folder), sub)) as files:
            for file in files:
                uid = _UID.search(file.name)
                if uid and uid[1] not in here and (mark := _mark(file.path)) and mark not in marks:
                    return "a message has come that it does not know of, and would come again"
    return ""


def _mark(path: bytes) -> bytes:
    """The mark mbsync gave a message when it stored it."""
    with open(path, "rb") as f:
        for line in f:
            if line in (b"\n", b"\r\n"):
                break
            if line.startswith(b"X-TUID: "):
                return line[8:].strip()
    return b""
