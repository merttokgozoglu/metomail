"""A local archive's Maildir: delivering messages into it, and applying queued
changes (moves, deletions, filed copies) to its files.

An IMAP account's server is the source of truth, and every move is made there
first (:class:`metomail.imap.WriteClient`). A local archive has no server: its
Maildir is all there is. :class:`LocalClient` offers ``WriteClient``'s
interface, so the queue in :mod:`metomail.actions` runs unchanged: a message is
found by Message-ID in one named folder, and a move is one ``rename`` within
the Maildir, so there is never a moment without the file.

One rule differs. When several messages in a folder share a Message-ID, a
server change leaves them alone, since which one was meant cannot be known.
Here all of them are moved or deleted: they are what the web UI shows as that
one message, and a backup often holds both deliveries of a list mail.
"""

from __future__ import annotations

import itertools
import logging
import os
import re
import secrets
import socket
import time
from pathlib import Path
from typing import Literal

from metomail.imap import Outcome, message_id_of
from metomail.notmuch import Notmuch, NotmuchError, _current_file, folder_query, id_query

log = logging.getLogger("metomail.localstore")

# (Message-ID, folder) → when files were moved there beside others of the same
# message, from which folder, and their names without flags.
Beside = dict[tuple[str, str], tuple[float, str, set[str]]]

# Maildir flags metomail writes, in the ASCII order the Maildir spec asks for.
# T (trashed) is never written: mbsync and other tools expunge such files.
MAILDIR_FLAGS = "DFPRS"
_IMAP_FLAGS = {"\\seen": "S", "\\flagged": "F", "\\answered": "R", "\\draft": "D"}

_counter = itertools.count()
_HOST = re.sub(r"[^A-Za-z0-9.-]", "_", socket.gethostname() or "localhost")[:64]


class LocalStoreError(OSError):
    pass


def maildir_flags(flags: str) -> str:
    """Known Maildir flag letters of ``flags``, sorted, each once."""
    return "".join(sorted({c for c in flags if c in MAILDIR_FLAGS}))


def flags_from_imap(flags: str) -> str:
    """Maildir flags for an IMAP flag list such as ``(\\Seen \\Draft)``."""
    return maildir_flags(
        "".join(_IMAP_FLAGS.get(f.lower(), "") for f in flags.strip("() ").split())
    )


def folder_path(mail_dir: Path, folder: str) -> Path:
    """The directory of a Maildir folder, refusing anything outside the mail dir
    or that is not an ordinary folder name."""
    parts = folder.split("/")
    if not folder or any(
        not p or p in (".", "..", "cur", "new", "tmp") or p.startswith(".") or "\0" in p
        for p in parts
    ):
        raise LocalStoreError(f"Not a usable folder name: {folder!r}")
    path = mail_dir.joinpath(*parts)
    if not path.resolve().is_relative_to(mail_dir.resolve()):
        raise LocalStoreError(f"Folder outside the mail directory: {folder!r}")
    return path


def ensure_folder(mail_dir: Path, folder: str) -> Path:
    path = folder_path(mail_dir, folder)
    for sub in ("cur", "new", "tmp"):
        (path / sub).mkdir(parents=True, exist_ok=True)
    return path


def unique_name() -> str:
    """A Maildir unique name: time, then a sequence, process and random part."""
    now = time.time()
    micro = int((now % 1) * 1_000_000)
    return f"{int(now)}.M{micro}P{os.getpid()}Q{next(_counter)}R{secrets.token_hex(4)}.{_HOST}"


def deliver(
    mail_dir: Path, folder: str, raw: bytes, flags: str = "", stem: str | None = None
) -> Path:
    """Store ``raw`` in ``folder`` the Maildir way: written whole into ``tmp``,
    synced, then linked into ``cur`` under a name no other file has. Readers
    (notmuch, the server itself) never see a partial file.

    With ``stem``, a name that stands for this message in this folder, a file
    already there under it is taken for the message: an import cut short
    before it was remembered does not store it twice."""
    directory = ensure_folder(mail_dir, folder)
    name = f"{stem}.{_HOST}" if stem else unique_name()
    tmp = directory / "tmp" / unique_name()
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        target = directory / "cur" / f"{name}:2,{maildir_flags(flags)}"
        try:
            os.link(tmp, target)  # fails rather than replace an existing file
        except FileExistsError:
            if not stem:
                raise
    finally:
        tmp.unlink(missing_ok=True)
    _sync_dir(target.parent)
    return target


def _sync_dir(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _stem(path: Path) -> str:
    """A Maildir file's name without its flags, which change."""
    return path.name.partition(":2,")[0]


class LocalClient:
    """``WriteClient`` for a local archive: the same operations on its files.

    Files are found through notmuch, whose index lags behind the renames made
    here until the next ``notmuch new``; files moved or filed during this run
    are therefore remembered, so a trash followed by its undo in one batch
    finds the message where the trash put it.
    """

    # How long an undo finds what a move put beside another copy; the web UI
    # offers it for seconds.
    UNDO_SECONDS = 600.0

    def __init__(self, nm: Notmuch, beside: Beside | None = None):
        self.nm = nm
        # Files moved into a folder that had a copy of the message already,
        # kept by the account's service from one run to the next.
        self._beside: Beside = {} if beside is None else beside
        self.mail_dir = nm.mail_dir
        # Kept for the queue's sake; local files are found by Message-ID alone.
        self.uids: dict[str, dict[str, tuple[int, int] | None]] = {}
        self._placed: dict[str, dict[str, set[Path]]] = {}

    def close(self) -> None:
        pass

    def __enter__(self) -> LocalClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def ensure(self, folder: str) -> None:
        ensure_folder(self.mail_dir, folder)

    # --- finding -------------------------------------------------------------

    def _files(self, folder: str, message_id: str) -> list[Path]:
        directory = folder_path(self.mail_dir, folder)
        found: set[Path] = set()
        try:
            query = f"{id_query(message_id)} and {folder_query(folder)}"
            names = self.nm.search_files(query, check=True)
        except NotmuchError as exc:
            # Not "it is not there": the change would be dropped as done.
            raise LocalStoreError(f"Cannot look up a message in {folder}: {exc}") from exc
        except ValueError as exc:
            log.warning("Cannot look up a message in %s: %s", folder, exc)
            names = []
        for name in names:
            current = _current_file(Path(name), self.mail_dir)
            if current is not None and current.parent.parent == directory:
                found.add(current)
        for path in self._placed.get(message_id, {}).get(folder, set()):
            current = _current_file(path, self.mail_dir)
            if current is not None:
                found.add(current)
        return sorted(found)

    def _locate(self, sources: list[str], message_id: str) -> tuple[str, list[Path]]:
        """The first of ``sources`` that has the message, and its files there."""
        for source in sources:
            files = self._files(source, message_id)
            if files:
                return source, files
        return "", []

    def _remember(self, message_id: str, folder: str, path: Path) -> None:
        self._placed.setdefault(message_id, {}).setdefault(folder, set()).add(path)

    # --- writing -------------------------------------------------------------

    def move(self, sources: list[str], message_id: str, dest: str) -> str:
        source, files = self._locate([s for s in sources if s != dest], message_id)
        when, origin, names = self._beside.pop((message_id, source), (0.0, "", set()))
        if origin == dest and time.time() - when < self.UNDO_SECONDS:
            # An undo: only what was moved goes back, not the copy this folder
            # had before (a message filed in two folders).
            files = [f for f in files if _stem(f) in names] or files
        if files and self._files(dest, message_id):
            self._beside[message_id, dest] = (time.time(), source, {_stem(f) for f in files})
        for path in files:
            target = ensure_folder(self.mail_dir, dest) / path.parent.name / path.name
            if target.exists():
                raise LocalStoreError(f"{dest} already holds a file named {path.name}")
            os.rename(path, target)
            self._placed.get(message_id, {}).get(source, set()).discard(path)
            self._remember(message_id, dest, target)
        return Outcome.DONE if files else Outcome.ABSENT

    def delete(self, sources: list[str], message_id: str) -> str:
        source, files = self._locate(sources, message_id)
        for path in files:
            path.unlink()
            self._placed.get(message_id, {}).get(source, set()).discard(path)
        return Outcome.DONE if files else Outcome.ABSENT

    def append(
        self,
        folder: str,
        raw: bytes,
        flags: str = "(\\Seen)",
        date: float | None = None,
        unless: Literal["message-id", "same", "never"] = "message-id",
    ) -> None:
        """File ``raw`` in ``folder`` unless an earlier attempt already did, as
        ``WriteClient.append``. Imports deliver their files themselves."""
        mid = message_id_of(raw)
        if mid and unless != "never" and self._files(folder, mid):
            log.info("%s already holds this message; not filing it twice", folder)
            return
        path = deliver(self.mail_dir, folder, raw, flags_from_imap(flags))
        if date:
            os.utime(path, (date, date))
        if mid:
            self._remember(mid, folder, path)

    def gmail_restore(self, trash_or_spam: list[str], message_id: str) -> str:
        raise LocalStoreError("A local archive has no Gmail labels")

    def gmail_labels(self, message_id: str, add: list[str], remove: list[str]) -> str:
        raise LocalStoreError("A local archive has no Gmail labels")
