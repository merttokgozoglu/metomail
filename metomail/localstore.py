"""A local archive's Maildir: delivering messages into it, and applying queued
changes (moves, deletions, filed copies) to its files.

An IMAP account's server is the source of truth, and every move is made there
first (:class:`metomail.imap.WriteClient`). A local archive has no server: its
Maildir is all there is. :class:`LocalClient` offers ``WriteClient``'s
interface, so the queue in :mod:`metomail.actions` runs unchanged and keeps
its semantics: a message is found by Message-ID in one named folder; when
several files there share that Message-ID, nothing is done; a move is one
``rename`` within the Maildir, so there is never a moment without the file.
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

from metomail.imap import Outcome, message_id_of
from metomail.notmuch import Notmuch, NotmuchError, _current_file, folder_query, id_query

log = logging.getLogger("metomail.localstore")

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


def deliver(mail_dir: Path, folder: str, raw: bytes, flags: str = "") -> Path:
    """Store ``raw`` in ``folder`` the Maildir way: written whole into ``tmp``,
    synced, then linked into ``cur`` under a name no other file has. Readers
    (notmuch, the server itself) never see a partial file."""
    directory = ensure_folder(mail_dir, folder)
    name = unique_name()
    tmp = directory / "tmp" / name
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        target = directory / "cur" / f"{name}:2,{maildir_flags(flags)}"
        os.link(tmp, target)  # fails rather than replace an existing file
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


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return -1


class LocalClient:
    """``WriteClient`` for a local archive: the same operations on its files.

    Files are found through notmuch, whose index lags behind the renames made
    here until the next ``notmuch new``; files moved or filed during this run
    are therefore remembered, so a trash followed by its undo in one batch
    finds the message where the trash put it.
    """

    def __init__(self, nm: Notmuch):
        self.nm = nm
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
            names = self.nm.search_files(f"{id_query(message_id)} and {folder_query(folder)}")
        except (NotmuchError, ValueError) as exc:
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

    def _locate(self, sources: list[str], message_id: str) -> tuple[str, Path] | str:
        for source in sources:
            files = self._files(source, message_id)
            if len(files) > 1:
                log.warning(
                    "Not touching %d files that share one Message-ID in %s", len(files), source
                )
                return Outcome.AMBIGUOUS
            if files:
                return source, files[0]
        return Outcome.ABSENT

    def _remember(self, message_id: str, folder: str, path: Path) -> None:
        self._placed.setdefault(message_id, {}).setdefault(folder, set()).add(path)

    # --- writing -------------------------------------------------------------

    def move(self, sources: list[str], message_id: str, dest: str) -> str:
        found = self._locate([s for s in sources if s != dest], message_id)
        if isinstance(found, str):
            return found
        source, path = found
        target = ensure_folder(self.mail_dir, dest) / path.parent.name / path.name
        if target.exists():
            raise LocalStoreError(f"{dest} already holds a file named {path.name}")
        os.rename(path, target)
        self._placed.get(message_id, {}).get(source, set()).discard(path)
        self._remember(message_id, dest, target)
        return Outcome.DONE

    def delete(self, sources: list[str], message_id: str) -> str:
        found = self._locate(sources, message_id)
        if isinstance(found, str):
            return found
        source, path = found
        path.unlink()
        self._placed.get(message_id, {}).get(source, set()).discard(path)
        return Outcome.DONE

    def append(
        self,
        folder: str,
        raw: bytes,
        flags: str = "(\\Seen)",
        date: float | None = None,
        same_size: bool = False,
    ) -> None:
        """File ``raw`` in ``folder`` unless an earlier attempt already did
        (as ``WriteClient.append``, ``same_size`` also compares sizes)."""
        mid = message_id_of(raw)
        files = self._files(folder, mid) if mid else []
        if files and (not same_size or any(_size(f) == len(raw) for f in files)):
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
