"""Folders that were deleted and made again on the server, under the same name.

Such a folder numbers its messages anew, and a new UIDVALIDITY says so. mbsync
then goes by its pairs, the "<UID there> <UID here>" of every message in
``.mbsyncstate`` (isync 1.4.4 and 1.5.1, ``box_loaded`` in its sync.c):

- When none contradicts the new numbers, because none is left or the messages
  are the same, it accepts them. But it goes on from MaxPulledUid, the last
  number of the old folder: messages up to that one never come, and nothing
  says so. MaxPulledUid is set to 0 here, and mbsync looks at every message
  again. That doubles nothing: a pair stays for as long as its message is in
  one of the two places, so what is on the server without a pair is not here.
  Nor is what has a pair with "0" for here, which is from the old folder (its
  message was marked as deleted there). It would keep the new message with that
  number from coming, and goes.
- Otherwise it refuses the folder, with every sync. Without a message here,
  nothing can be lost or come twice: the pairs are forgotten, and mbsync begins
  with the folder as with a new one. With messages here it is left alone. They
  may be the only ones there are (the server was restored from an old backup),
  or be in the new folder under other numbers (it was moved), and some may
  still have to go up. Nobody can tell which without reading all of both.
"""

from __future__ import annotations

import fcntl
import logging
import os
import re
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from pathlib import Path

from metomail.mbsync import STATE
from metomail.mbsync_journal import JOURNAL, LOCK

log = logging.getLogger("metomail.mbsync")

_LAST = re.compile(rb"^MaxPulledUid \d+$", re.MULTILINE)
_NOT_HERE = re.compile(rb"^\d+ 0(?: .*)?\n", re.MULTILINE)


def fetch_from_the_first(mail_dir: Path, known: dict[str, int]) -> set[str]:
    """Have mbsync look at all messages of each folder whose new UIDVALIDITY it
    has accepted. Returns those folders: they need another mbsync.

    ``known`` has the UIDVALIDITY of every folder as of the last call, and is
    brought up to date. To be kept between syncs, or a server that is stopped
    right after mbsync would never learn of it. The caller holds the account's
    sync lock and runs no mbsync, as below.
    """
    anew, now = set(), {}
    for name, folder in _folders(mail_dir, STATE):
        validity = _validity(folder / STATE)
        before = known.get(name, validity)
        if validity and before != validity and _rewind(folder):
            log.warning("%s was made again on the server: looks at all its messages", folder)
            anew.add(name)
            before = validity
        if before:  # the old one still, if it could not be done now
            now[name] = before
    known.clear()
    known.update(now)
    return anew


def start_over(mail_dir: Path, refused: Collection[str]) -> set[str]:
    """Have mbsync begin anew with those of the ``refused`` folders that have no
    message here. Returns them: they need another mbsync."""
    anew = set()
    for name, folder in _folders(mail_dir, STATE, JOURNAL) if refused else ():
        if name not in refused:
            continue
        try:
            with _locked(folder):
                if not _empty(folder):
                    continue
                # An interrupted sync can have nothing to upload then, either.
                # Its journal first: without the state it would be an error.
                for file in (JOURNAL, f"{STATE}.new", STATE):
                    (folder / file).unlink(missing_ok=True)
        except OSError as exc:
            log.warning("%s: cannot begin anew with it: %s", folder, exc)
            continue
        log.warning("%s was made again on the server, and is empty here: begins anew", folder)
        anew.add(name)
    return anew


def _folders(mail_dir: Path, *having: str) -> Iterator[tuple[str, Path]]:
    """The folders with one of these files, by name."""
    for path, folders, files in os.walk(mail_dir):
        folders[:] = [f for f in folders if f not in ("cur", "new", "tmp", ".notmuch")]
        if not set(having).isdisjoint(files):
            yield Path(path).relative_to(mail_dir).as_posix(), Path(path)


def _validity(state: Path) -> int:
    """The server's UIDVALIDITY in a state file; 0 if it has none."""
    try:
        with open(state, "rb") as f:
            for line in f:
                match line.split():
                    case []:  # the pairs follow
                        break
                    case [b"FarUidValidity", number] if number.isdigit():
                        return int(number)
    except OSError as exc:
        log.warning("%s: %s", state, exc)
    return 0


def _rewind(folder: Path) -> bool:
    """Set MaxPulledUid to 0, and forget the pairs whose message is not here.
    False if it cannot be done now."""
    state = folder / STATE
    try:
        with _locked(folder):
            if (folder / JOURNAL).exists() and (folder / f"{STATE}.new").exists():
                return False  # mbsync finishes an interrupted sync first
            head, blank, pairs = state.read_bytes().partition(b"\n\n")
            head, found = _LAST.subn(b"MaxPulledUid 0", head)
            if not blank or found != 1:
                raise OSError("its state file is not as expected")
            new = folder / f"{STATE}.metomail"
            try:
                with open(new, "wb") as f:
                    f.write(head + blank + _NOT_HERE.sub(b"", pairs))
                    f.flush()
                    os.fsync(f.fileno())
                new.replace(state)
            finally:
                new.unlink(missing_ok=True)
            at = os.open(folder, os.O_RDONLY)  # before the caller notes it as done
            try:
                os.fsync(at)
            finally:
                os.close(at)
    except OSError as exc:
        log.warning("%s was made again on the server, and may lack messages: %s", folder, exc)
        return False
    return True


@contextmanager
def _locked(folder: Path) -> Iterator[None]:
    """Hold mbsync's own lock: one that outlived a killed server may be at work."""
    with open(folder / LOCK, "ab") as lock:
        fcntl.lockf(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def _empty(folder: Path) -> bool:
    """Whether no message is in a folder; one that cannot be read is an error."""
    for sub in ("cur", "new"):
        with os.scandir(folder / sub) as files:
            if any(True for _ in files):
                return False
    return True
