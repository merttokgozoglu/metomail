"""Importing mail from exports and backups.

Two kinds of source (:mod:`metomail.sources` reads them):

* **tuta** — Tuta's mail export: ``.eml`` files, one folder per Tuta folder
  (named in the language of the app that exported them: "Gelen Kutusu",
  "Posteingang"), inside a ``TutaExport-<date>`` folder. Older exports put
  every file in one folder. Tuta offers no IMAP, so an export is how its mail
  gets here; any other folder tree of ``.eml`` files is read the same way.
* **maildir** — a Maildir backup of a mail server that is gone: Maildir++
  (Dovecot's default, Courier: ``.Sent``, ``.INBOX.Work``) or folders in
  folders (Dovecot's ``LAYOUT=fs``, mbsync, metomail's own mail directory).
  Folder names in IMAP's modified UTF-7 are decoded, and the Maildir flags
  (read, starred, answered, draft) kept; "trashed" is not.

Folders whose names say what they are (Sent, Taslaklar, Junk…) go to the
account's folder for that role; the rest become folders of their own.

Where the mail goes depends on the account:

* a **local archive** gets the files delivered into its Maildir at once
  (:mod:`metomail.localstore`), then indexed;
* an **IMAP account** gets them uploaded to its server: each message is
  spooled and queued for an ``APPEND``, behind the user's own changes, so the
  server is written first and mbsync brings the messages down. The date it
  arrived becomes its INTERNALDATE.

The source is only read. **What is left out** is decided by content, never by
Message-ID alone: devices reuse one, drafts share it with the mail they became,
and anybody can send mail with the Message-ID of another.

* Every imported message is remembered by a digest of its bytes and its folder
  in the source. Importing the source again adds nothing, and mail deleted
  since stays deleted.
* A message that the account already had, in the same place (Sent, Drafts,
  Trash, Spam, or anywhere else), is left out and remembered as well. It is
  the same when its sender, date, subject and text are (``content_of``).
* Within one source everything is kept: a message filed in two folders goes to
  both, and one that came directly and through a mailing list stays two. So a
  message is only left out because of another copy when the source has no more
  of it, which is known at the end (``Importer._late``).
"""

from __future__ import annotations

import bz2
import contextlib
import errno
import fcntl
import hashlib
import importlib
import json
import logging
import os
import re
import stat
import threading
import time
import zlib
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, fields
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any, NamedTuple

from metomail.accounts import Account
from metomail.imap import message_id_of
from metomail.localstore import deliver
from metomail.maildir import ensure_database, reconcile, role_folder
from metomail.mbsync import (
    has_mail,
    has_synced,
    local_folder,
    local_part,
    nested_under_inbox,
)
from metomail.notmuch import NotmuchError, id_query
from metomail.sources import (
    KINDS,
    TUTA_NAME,
    ImportError_,
    Kind,
    Source,
    SourceFolder,
    clean_part,
    detect,
    list_sources,
    resolve_source,
    role_for,
    scan,
    shown,
)

if TYPE_CHECKING:
    from metomail.service import AccountService

__all__ = [
    "KINDS",
    "ImportBusy",
    "ImportError_",
    "ImportJobs",
    "Importer",
    "Kind",
    "Report",
    "Source",
    "SourceFolder",
    "clean_part",
    "detect",
    "list_sources",
    "resolve_source",
    "role_for",
    "run_import",
    "scan",
    "shown",
]

log = logging.getLogger("metomail.importer")

MAX_MESSAGE = 64 * 1024 * 1024  # larger files are skipped, not read
CHUNK = 200
CHUNK_BYTES = 64 * 1024 * 1024  # a batch holds at most about this much mail in memory
INDEX_EVERY = 5000  # a large import into a local archive shows up as it goes
SAVE_EVERY = 2.0  # seconds between saves of the progress
MAX_SKIPPED = 10  # files named in the report as skipped; the rest are counted
MAX_ID = 180  # notmuch keeps longer Message-IDs under a digest
MAX_NOTES = 50
# A file changed this recently may still be being written (an export running
# into the import folder): it is tried again at the end, and if it is still
# being written then, waits for the next import rather than going in cut short
# and being remembered as imported.
SETTLE_SECONDS = 5.0
# Failures of the disk or the process, not of one message: these end an import.
_FATAL = {errno.ENOSPC, errno.EDQUOT, errno.EROFS, errno.EIO, errno.EMFILE, errno.ENFILE}

_HEADER_LINE = re.compile(rb"^[!-9;-~]+:")


# --- reading a message ------------------------------------------------------------


class Unsettled(Exception):
    """A file still being written."""


class Unreadable(Exception):
    """A file that cannot be opened."""


class NotMail(Exception):
    """A file that is no message, or too large for one."""


def _open_below(root: Path, path: Path) -> int:
    """Open a file below ``root``, following no symbolic link on the way: what
    was a folder when the source was scanned may be a link by now."""
    flags = os.O_RDONLY | os.O_NOFOLLOW
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        *folders, name = path.relative_to(root).parts
        for part in folders:
            below = os.open(part, flags | os.O_DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = below
        return os.open(name, flags | os.O_NONBLOCK, dir_fd=fd)
    finally:
        os.close(fd)


class Message(NamedTuple):
    raw: bytes
    mtime: float


def read_message(path: Path, root: Path | None = None) -> Message:
    """A message file below ``root``. Raises ``NotMail`` for one that is too
    large, a link or without a mail header, ``Unreadable``, and ``Unsettled``
    for one changed in the last few seconds."""
    try:
        fd = _open_below(root or path.parent, path)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise NotMail("a symbolic link") from exc
        if exc.errno in (errno.EMFILE, errno.ENFILE):
            raise
        raise Unreadable(exc.strerror or "cannot be opened") from exc
    with os.fdopen(fd, "rb") as f:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise NotMail("not a file")
        if 0 <= time.time() - info.st_mtime < SETTLE_SECONDS:
            raise Unsettled(path.name)
        if info.st_size > MAX_MESSAGE:
            raise NotMail(f"larger than {MAX_MESSAGE // 1024 // 1024} MiB")
        try:
            raw = f.read(MAX_MESSAGE + 1)
        except OSError as exc:
            raise Unreadable(exc.strerror or "cannot be read") from exc
    # A byte order mark or blank lines in front, as some exports have.
    raw = _unpack(raw).removeprefix(b"\xef\xbb\xbf").lstrip(b"\r\n")
    if raw.startswith(b"From "):  # an mbox separator line some tools leave in
        raw = raw.split(b"\n", 1)[1] if b"\n" in raw else b""
    lines = _split(raw)[0].splitlines()
    if not lines or not _HEADER_LINE.match(lines[0]):
        raise NotMail("not a mail message")
    names = {line.split(b":", 1)[0].strip().lower() for line in lines if _HEADER_LINE.match(line)}
    if not names & {b"from", b"date", b"subject", b"message-id", b"to"}:
        raise NotMail("not a mail message")
    return Message(raw, info.st_mtime)


def _unpack(raw: bytes) -> bytes:
    """A message as it was before Dovecot's compression plugin stored it."""
    unpacker: Any
    if raw.startswith(b"\x1f\x8b"):
        unpacker = zlib.decompressobj(wbits=31)
    elif raw.startswith(b"BZh"):
        unpacker = bz2.BZ2Decompressor()
    elif raw.startswith(b"\x28\xb5\x2f\xfd"):
        try:
            unpacker = importlib.import_module("compression.zstd").ZstdDecompressor()
        except ImportError as exc:
            raise NotMail("compressed with zstd, which needs Python 3.14") from exc
    else:
        return raw
    try:
        out: bytes = unpacker.decompress(raw, MAX_MESSAGE + 1)
    except Exception as exc:  # each module has an error of its own
        raise NotMail("compressed, and damaged") from exc
    if len(out) > MAX_MESSAGE:
        raise NotMail(f"larger than {MAX_MESSAGE // 1024 // 1024} MiB")
    if not unpacker.eof:
        raise NotMail("compressed, and cut short")
    return out


def _split(raw: bytes) -> tuple[bytes, bytes]:
    """A message's header and body."""
    m = re.search(rb"\r?\n\r?\n", raw)
    return (raw[: m.start()], raw[m.end() :]) if m else (raw, b"")


def digest(raw: bytes) -> str:
    """The same message whatever its line endings (Tuta writes CRLF, Maildirs LF)."""
    return "sha256:" + hashlib.sha256(raw.replace(b"\r\n", b"\n").rstrip()).hexdigest()


def _header(head: bytes, name: bytes) -> bytes:
    """A header's first value, unfolded; empty when there is none."""
    m = re.search(rb"^" + name + rb":[ \t]*(.*(?:\r?\n[ \t].*)*)", head, re.I | re.M)
    return b" ".join(m[1].split()) if m else b""


def content_of(raw: bytes) -> str:
    """A digest of what makes two files the same mail: sender, date, subject,
    Message-ID and everything below the header. The rest of the header is the
    way it took (Received, a list's or a server's own lines); it only counts
    for mail with neither date nor Message-ID, of which a device may send the
    same text every night."""
    head, body = _split(raw)
    values = [_header(head, name) for name in (b"from", b"subject", b"message-id", b"date")]
    if not any(values[2:]):
        values.append(_header(head, b"received"))
    h = hashlib.sha256(b"\n".join(values) + b"\n\n")
    h.update(body.replace(b"\r\n", b"\n").rstrip())
    return h.hexdigest()


def _id(mid: str) -> str:
    try:
        return id_query(mid)
    except ValueError:
        return ""


def _query_for(raw: bytes) -> str:
    """A notmuch query that finds a message if the account has it: by its
    Message-ID, else by its date, to the second. Empty when it has neither."""
    mid = message_id_of(raw)
    if mid and mid.isascii() and len(mid) <= MAX_ID and _id(mid):
        return _id(mid)
    when = _date(raw)
    return f"date:@{int(when)}..@{int(when)}" if when is not None and when >= 0 else ""


def arrival(path: Path, message: Message, kind: Kind) -> float | None:
    """When a message arrived: a Maildir file's time (Dovecot keeps it there);
    for an export, the date in Tuta's file name, else the Date header. None
    for a time before 1970 or in the future, which a server may refuse."""
    when = message.mtime if kind == "maildir" else _exported(path, message.raw)
    if when is None or not 86400 <= when <= time.time() + 86400:
        return None
    return when


def _exported(path: Path, raw: bytes) -> float | None:
    m = TUTA_NAME.match(path.name)
    if m:
        try:
            year, month, day, hour, minute, second = (int(g) for g in m.groups())
            return time.mktime((year, month, day, hour, minute, second, 0, 0, -1))
        except (OverflowError, ValueError):
            pass
    return _date(raw)


def _date(raw: bytes) -> float | None:
    value = _header(_split(raw)[0], b"date").decode("ascii", "replace")
    try:
        return parsedate_to_datetime(value).timestamp()
    except (TypeError, ValueError, IndexError, OverflowError):
        return None


# --- where it goes ----------------------------------------------------------------


def destination(svc: AccountService, folder: SourceFolder) -> tuple[str, str | None]:
    """(the account's local folder for a source folder, the role to record
    once a server without that role's folder has one)."""
    from metomail.actions import Actions

    account = svc.account
    if folder.role == "inbox":
        return role_folder(account, "inbox") or "INBOX", None
    if folder.role == "archive" and account.topology == "allmail" and account.roles.get("all"):
        return local_folder(account, account.roles["all"]), None  # Gmail: All Mail only
    if folder.role:
        return Actions(svc)._destination(folder.role)
    return user_folder(account, folder.parts), None


def user_folder(account: Account, parts: tuple[str, ...]) -> str:
    """The local folder for a folder of its own, named as the server names it
    (modified UTF-7), under INBOX on servers that keep every folder there."""
    sep = account.separator or "/"
    names = [local_part(p.replace(sep, "_") if sep != "/" else p) for p in parts]
    if nested_under_inbox(account) and names[0].upper() != "INBOX":
        names = ["INBOX", *names]
    if names[0].upper() == "INBOX":
        names[0] = "INBOX"
    return "/".join(names)


def _flags_imap(flags: str) -> str:
    names = {"S": "\\Seen", "F": "\\Flagged", "R": "\\Answered", "D": "\\Draft"}
    return "(" + " ".join(names[c] for c in flags if c in names) + ")"


# --- importing ------------------------------------------------------------------


@dataclass
class Report:
    account: str
    source: str
    kind: Kind
    total: int
    state: str = "running"  # running | done | stopped | error | interrupted
    done: int = 0  # files looked at
    imported: int = 0
    duplicates: int = 0  # already there, or imported before
    gone: int = 0  # of those, how many the account no longer has: deleted since
    skipped: int = 0  # not mail, too large
    unreadable: int = 0  # files that could not be opened
    failed: int = 0  # could not be stored: tried again by the next import
    unsettled: int = 0  # still being written; left for the next import
    added: int = 0  # new in the source since the import began
    complete: bool = True  # nothing else in the source was left out
    queued: bool = False  # uploads wait in the account's queue (IMAP accounts)
    folders: dict[str, int] = field(default_factory=dict)  # destination -> imported
    errors: list[str] = field(default_factory=list)
    error: str = ""
    started: float = field(default_factory=time.time)
    finished: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {f.name: getattr(self, f.name) for f in fields(self)} | {"whole": self.whole}

    @property
    def whole(self) -> bool:
        """Whether the source may go: every file in it is accounted for, and
        all of its mail is in the account or on its way to the server."""
        out = self.gone + self.skipped + self.unreadable + self.failed + self.unsettled + self.added
        return self.state == "done" and self.complete and not out and not self.error

    def note(self, message: str) -> None:
        if len(self.errors) < MAX_NOTES:
            self.errors.append(message)


class Item(NamedTuple):
    """A message read from a source."""

    path: Path
    flags: str
    message: Message
    digest: str
    content: str


class Later(NamedTuple):
    """A message to decide on when the whole source was seen."""

    folder: int  # by number, and the file's in it: there can be very many
    file: int
    digest: str
    copies: frozenset[str]  # other source folders it was imported from
    there: bool  # the account has this mail in this place, by content
    content: str
    query: str  # finds it in the account


# Places that count as different when asking whether the account has a message.
_APART = ("sent", "drafts", "trash", "spam")
_BIN = ("trash", "spam")


class Importer:
    """One import of one source into one account."""

    def __init__(
        self,
        svc: AccountService,
        source: Source,
        name: str = "",
        stop: threading.Event | None = None,
        on_progress: Callable[[Report], None] | None = None,
    ):
        self.svc = svc
        self.source = source
        self.stop = stop or threading.Event()
        self.on_progress = on_progress
        self.report = Report(
            account=svc.account.id,
            source=shown(name or source.root.name),
            kind=source.kind,
            total=source.messages,
            complete=source.complete,
            queued=not svc.account.local,
            errors=source.left.notes(),
        )
        self._lock: IO[bytes] | None = None
        self._saved = 0.0
        self._since_index = 0
        self._skipped = 0
        self._refused: set[str] = set()  # folders with a note on why
        # What this source has: (digest, folder), and the mail (place, content)
        # that is in the account because of it. Numbers, for their size.
        self._met: set[int] = set()
        self._ours: set[int] = set()
        self._later: list[Later] = []
        self._left_out: list[tuple[str, str]] = []  # what was: (query, content)
        # The account's folders for what counts apart. Gmail keeps sent mail
        # and drafts in All Mail with the rest.
        apart = ("trash", "spam") if svc.account.topology == "allmail" else _APART
        self._apart = {destination(svc, SourceFolder("", r, ()))[0]: r for r in apart}
        # What the last sync with the mail server could not do: folders here
        # that parted from the server's (deleted there, or it is another
        # server), whose mail proves nothing.
        trouble = None if svc.account.local else svc.store.get_meta(f"partial:{svc.account.id}")
        state = json.loads(trouble) if trouble else {}
        self._parted: dict[str, float] = state.get("folders") or {}
        self._doubt: str = "" if self._parted else state.get("error", "")
        self._unseen = 0  # uploaded to such a folder, and not to be seen here
        self._unsettled: list[tuple[int, int]] = []

    # --- one at a time ---------------------------------------------------------

    def acquire(self) -> None:
        """Take the account's import lock; raises ``ImportBusy``."""
        for _ in range(5):  # a status request may be looking at it (ImportJobs.busy)
            try:
                self._lock = _lock(self.svc)
                return
            except ImportBusy:
                time.sleep(0.05)
        self._lock = _lock(self.svc)

    def _release(self) -> None:
        if self._lock:
            self._lock.close()
            self._lock = None

    def run(self) -> Report:
        """Import it all. Raises ``ImportBusy``; what goes wrong later is in the
        report."""
        report = self.report
        if self._lock is None:
            self.acquire()
        state = "error"
        try:
            self._save()
            ensure_database(self.svc.nm)
            if self.svc.account.local:
                self.svc.nm.new()  # what an import cut short left unindexed
            state = "done" if self._import() else "stopped"
        except Exception as exc:
            report.error = shown(str(exc)) or type(exc).__name__
            log.exception("Import into %s failed", report.account)
        finally:
            if self._skipped > MAX_SKIPPED:
                report.note(f"…and {self._skipped - MAX_SKIPPED} more files skipped")
            try:
                self._finish()
            except (NotmuchError, OSError) as exc:
                report.error = report.error or f"Indexing failed: {exc}"
                state = "error"
            report.finished = time.time()
            report.state = state
            self._save()
            self._release()
        return report

    def _save(self) -> None:
        """Keep the report where every process and the next start find it."""
        self._saved = time.monotonic()
        store = self.svc.store
        store.set_meta(_key(self.report.account), json.dumps(self.report.to_dict()))

    def _import(self) -> bool:
        """False if it was stopped."""
        for number, folder in enumerate(self.source.folders):
            try:
                dest, record = destination(self.svc, folder)
            except (OSError, ValueError) as exc:
                # One folder that cannot be made does not stop the others.
                self.report.done += len(folder.files)
                self._failed(folder, len(folder.files), exc)
                continue
            for batch in self._batches(number, range(len(folder.files))):
                self._batch(number, batch, dest, record)
                self._progress()
            if self.stop.is_set():
                return False
        return self._late()

    def _progress(self) -> None:
        if self.on_progress:
            self.on_progress(self.report)
        if time.monotonic() - self._saved >= SAVE_EVERY:
            self._save()
        if self.svc.account.local and self._since_index >= INDEX_EVERY:
            try:
                self._index()
            except NotmuchError as exc:  # busy with a sync; the end indexes anyway
                log.warning(
                    "Indexing during the import into %s failed: %s", self.report.account, exc
                )

    # --- reading ---------------------------------------------------------------

    def _batches(
        self, number: int, numbers: range | list[int], last: bool = False
    ) -> Iterator[list[tuple[int, Item]]]:
        """The messages of a folder, read a batch at a time: at most CHUNK of
        them, and about CHUNK_BYTES, so a backup of large messages never
        holds gigabytes in memory."""
        folder = self.source.folders[number]
        batch: list[tuple[int, Item]] = []
        size = 0
        for i in numbers:
            if self.stop.is_set():
                break
            if not last:
                self.report.done += 1
            item = self._read(folder, number, i, last)
            if item is None:
                continue
            batch.append((i, item))
            size += len(item.message.raw)
            if len(batch) >= CHUNK or size >= CHUNK_BYTES:
                yield batch
                batch, size = [], 0
        if batch:
            yield batch

    def _read(self, folder: SourceFolder, number: int, i: int, last: bool) -> Item | None:
        path, flags = folder.files[i]
        report = self.report
        try:
            message = read_message(path, self.source.root)
        except Unsettled:
            if last:
                report.unsettled += 1
            else:
                self._unsettled.append((number, i))
            return None
        except NotMail as exc:
            report.skipped += 1
            self._skip(path, str(exc))
            return None
        except Unreadable as exc:
            report.unreadable += 1
            self._skip(path, f"NOT READ, {exc}")
            return None
        return Item(path, flags, message, digest(message.raw), content_of(message.raw))

    def _skip(self, path: Path, why: str) -> None:
        self._skipped += 1
        if self._skipped <= MAX_SKIPPED:
            self.report.note(f"{shown(path.name)}: {why}")

    # --- deciding --------------------------------------------------------------

    def _batch(
        self, number: int, items: list[tuple[int, Item]], dest: str, record: str | None
    ) -> None:
        store, account = self.svc.store, self.svc.account.id
        folder = self.source.folders[number]
        place = self._place(folder.name)
        known = store.imported(account, [item.digest for _, item in items])
        contents = self._have([item for _, item in items], place)
        for i, item in items:
            folders = known.get(item.digest, set())
            mark = hash((place, item.content))
            self._met.add(hash((item.digest, folder.name)))
            query = _query_for(item.message.raw)
            if folder.name in folders:
                self._there(query, item.content)
                self._ours.add(mark)
            elif folders or item.content in contents:
                there = item.content in contents
                copies = frozenset(folders)
                later = Later(number, i, item.digest, copies, there, item.content, query)
                self._later.append(later)
            elif self._put(folder, item, dest, record):
                known.setdefault(item.digest, set()).add(folder.name)
                self._ours.add(mark)

    def _place(self, name: str) -> str:
        """Sent, Drafts, Trash and Spam count apart from everywhere else."""
        return name if name in self._apart.values() else "mail"

    def _there(self, query: str, content: str) -> None:
        """Leave a message out: it is there, or was."""
        self.report.duplicates += 1
        if query:
            self._left_out.append((query, content))

    def _look(self) -> None:
        """See whether the account still has what was left out: nobody may take
        "already there" for an answer when it was deleted since."""
        if not self._left_out:
            return
        store, account = self.svc.store, self.report.account
        on_their_way: set[str] = set()
        if not self.svc.account.local:
            # Not in the index before the sync after their upload.
            fetched = float(store.get_meta(f"fetched:{account}") or 0)
            on_their_way = store.contents_on_their_way(account, fetched)
        elif self._since_index:
            self._index()
        left = [(q, content) for q, content in self._left_out if content not in on_their_way]
        try:
            for i in range(0, len(left), 500):
                self.report.gone += self._missing(left[i : i + 500])
        except (NotmuchError, ValueError) as exc:
            log.warning("Cannot check for messages deleted since: %s", exc)
            self.report.complete = False
            self.report.note(f"Could not check what was deleted here since: {exc}")
            return
        if self._unseen:
            self.report.complete = False
            self.report.note(
                f"{self._unseen} messages were uploaded to folders that no longer sync "
                f"({', '.join(sorted(self._parted))}). Whether they are still there, only the "
                "mail server knows."
            )
        if self._doubt:
            self.report.complete = False
            self.report.note(
                "What is here may not all be on the mail server. Sync, and import again. "
                f"(The last sync: {self._doubt})"
            )

    def _missing(self, left: list[tuple[str, str]]) -> int:
        """How many of these messages the account does not have. A shared
        Message-ID is no proof; a copy that the server changed on the way in
        is, when it is not another message known by itself."""
        here = self._contents([q for q, _ in left], lambda f: f not in self._parted)
        absent = [(q, content) for q, content in left if content not in here]
        if not absent:
            return 0
        others = self.svc.store.imported_content(self.report.account, list(here))
        changed = {_id(mid) for content, mid in here.items() if mid and content not in others}
        absent = [(q, content) for q, content in absent if q not in changed]
        if absent and self._parted:
            unseen = self.svc.store.contents_out_of_sight(self.report.account, self._parted)
            self._unseen += sum(content in unseen for _, content in absent)
            absent = [(q, content) for q, content in absent if content not in unseen]
        return len(absent)

    def _late(self) -> bool:
        """Decide what had to wait until all of the source was seen."""
        if self._unsettled:
            self.stop.wait(SETTLE_SECONDS)
            for number in dict.fromkeys(n for n, _ in self._unsettled):
                dest, record = destination(self.svc, self.source.folders[number])
                files = [i for n, i in self._unsettled if n == number]
                for batch in self._batches(number, files, last=True):
                    self._batch(number, batch, dest, record)
        for later in self._later:
            if self.stop.is_set():
                return False
            folder = self.source.folders[later.folder]
            # Imported from another folder: a second copy, if the source still
            # has the first; else it was moved since, and stays where it is.
            # Not in the bin, though: mail restored from there comes back.
            place = self._place(folder.name)
            binned = place not in _BIN and all(f in _BIN for f in later.copies)
            met = any(hash((later.digest, f)) in self._met for f in later.copies)
            moved = later.copies and not met and not binned
            # The account has this mail: another delivery of it, if the one it
            # has came from this source.
            had = later.there and hash((place, later.content)) not in self._ours
            wanted = not moved and not had
            again = self.svc.store.imported(self.report.account, [later.digest])
            if folder.name in again.get(later.digest, set()):
                self._there(later.query, later.content)  # twice in one folder
            elif wanted:
                item = self._read(folder, later.folder, later.file, last=True)
                if item is not None:
                    self._put(folder, item, *destination(self.svc, folder))
            else:
                self._there(later.query, later.content)
                if not later.copies and not self._doubt:
                    path = folder.files[later.file][0]
                    self._remember_as_there(later, folder, path)
            self._progress()
        if self.stop.is_set():
            return False
        self._look()
        if self.report.gone:
            self.report.note(
                f"{self.report.gone} messages were deleted here since they were first "
                "imported, and are not brought back"
            )
        self._see_what_came()
        return True

    def _see_what_came(self) -> None:
        """Count what was put into the source since it was scanned: an export
        or a copy that was still running."""

        def files(source: Source) -> set[tuple[Path, str]]:
            # A mail program may move a file from new/ to cur/, or change its flags.
            return {
                (p.parent.parent if p.parent.name in ("cur", "new") else p.parent, _stem(p.name))
                for folder in source.folders
                for p, _ in folder.files
            }

        try:
            now = scan(self.source.root, self.source.kind)
        except ImportError_ as exc:
            self.report.complete = False
            self.report.note(str(exc))
            return
        self.report.added = len(files(now) - files(self.source))
        if self.report.added:
            self.report.note(f"{self.report.added} files were added during the import")

    def _remember_as_there(self, later: Later, folder: SourceFolder, path: Path) -> None:
        """Mail the account had: deleted later, it stays deleted, like imported mail."""
        try:
            content = content_of(read_message(path, self.source.root).raw)
        except (NotMail, Unreadable, Unsettled):
            return
        self.svc.store.mark_imported(self.report.account, later.digest, folder.name, content, None)

    def _have(self, items: list[Item], place: str) -> set[str]:
        """Which of the messages the account has in the same place, by content:
        in its index, or imported and still on the way to the server, or
        deleted since."""
        store, account = self.svc.store, self.report.account
        known = store.imported_content(account, [item.content for item in items])
        found = {c for c, folders in known.items() if any(self._place(f) == place for f in folders)}
        queries = [q for item in items if (q := _query_for(item.message.raw))]

        def counts(folder: str) -> bool:
            # One message for notmuch may be a file in Sent and one in the
            # inbox: each counts for its own place.
            return self._apart.get(folder, "mail") == place and folder not in self._parted

        try:
            return found | set(self._contents(queries, counts))
        except NotmuchError as exc:
            # Rather twice than not at all.
            log.warning("Cannot check for messages already there: %s", exc)
            return found

    def _contents(self, queries: list[str], counts: Callable[[str], bool]) -> dict[str, str | None]:
        """The contents of the files the queries find in folders that count,
        with their Message-IDs."""
        found: dict[str, str | None] = {}
        for i in range(0, len(queries), 50):
            files = self.svc.nm.search_files(" or ".join(queries[i : i + 50]), check=True)
            for name in files:
                path = Path(name)
                if counts(os.path.relpath(path.parent.parent, self.svc.nm.mail_dir)):
                    with contextlib.suppress(OSError):
                        raw = path.read_bytes()
                        found[content_of(raw)] = message_id_of(raw)
        return found

    # --- storing ---------------------------------------------------------------

    def _failed(self, folder: SourceFolder, messages: int, exc: Exception) -> None:
        """Count what could not be stored, and say why once per folder."""
        if isinstance(exc, OSError) and exc.errno in _FATAL:
            raise exc
        self.report.failed += messages
        log.warning("Cannot import into a folder of %s: %s", self.report.account, exc)
        if folder.name not in self._refused:
            self._refused.add(folder.name)
            self.report.note(f"Folder {folder.label}: {shown(str(exc))}")

    def _put(self, folder: SourceFolder, item: Item, dest: str, record: str | None) -> bool:
        """Store a message, or queue it for the server, and remember it."""
        raw, dig = item.message.raw, item.digest
        when = arrival(item.path, item.message, self.source.kind)
        upload = None
        try:
            if self.svc.account.local:
                # The name stands for this message from this folder, so one
                # stored before an import was killed is not stored again.
                stem = f"{int(when or 0):010d}.I{_sha1(f'{dig} {folder.name}'.encode())}"
                path = deliver(self.svc.nm.mail_dir, dest, raw, item.flags, stem)
                if when and path.exists():
                    os.utime(path, (when, when))
            else:
                from metomail.actions import Actions

                flags = _flags_imap(item.flags)
                ask = bool(self._doubt) or dest in self._parted
                upload = Actions(self.svc).spool(
                    dest, raw, flags, record, when, (dig, folder.name), ask
                )
        except (OSError, ValueError) as exc:
            self._failed(folder, 1, exc)
            return False
        # Remembered at once, and with its upload: an import cut short here
        # neither repeats nor loses what it already stored.
        self.svc.store.mark_imported(self.report.account, dig, folder.name, item.content, upload)
        self.report.imported += 1
        self.report.folders[dest] = self.report.folders.get(dest, 0) + 1
        self._since_index += 1
        return True

    def _index(self) -> None:
        self._since_index = 0
        self.svc.nm.new()
        reconcile(self.svc.nm, self.svc.account, full=False)
        self.svc.invalidate_counts()

    def _finish(self) -> None:
        if self.report.imported:
            if self.svc.account.local:
                self._index()
            # A local archive's sync tells the web UI to refresh the list and
            # the folders; an IMAP account's uploads go out with it.
            self.svc.kick()


def _stem(name: str) -> str:
    """A Maildir file's name without its flags."""
    return re.split(r"[:;!_]2,", name, maxsplit=1)[0]


def _sha1(data: bytes) -> str:
    return hashlib.sha1(data, usedforsecurity=False).hexdigest()


def run_import(
    svc: AccountService,
    root: Path,
    kind: Kind | None = None,
    name: str = "",
    stop: threading.Event | None = None,
    on_progress: Callable[[Report], None] | None = None,
) -> Report:
    source = scan(root, kind)
    return Importer(svc, source, name, stop, on_progress).run()


# --- one import per account ---------------------------------------------------------


class ImportBusy(RuntimeError):
    pass


def _key(account_id: str) -> str:
    return f"import:{account_id}"


def _lock(svc: AccountService) -> IO[bytes]:
    """An account's import lock, held by whichever process imports into it
    (the server or the command line) for as long as the file is open."""
    path = svc.accounts.dir(svc.account.id) / "import.lock"
    f = path.open("ab")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        f.close()
        raise ImportBusy("An import into this account is already running") from exc
    return f


def check_ready(svc: AccountService) -> None:
    """Refuse an import into an IMAP account whose mail is not here yet: which
    messages its server has is not known then, and all of them would be
    uploaded a second time."""
    mail_dir = svc.nm.mail_dir
    if not (mail_dir / ".notmuch").exists() and has_mail(mail_dir):
        raise ImportError_("The search index is being built. Import when it is ready.")
    if not svc.account.local and not has_synced(svc.account, mail_dir):
        raise ImportError_(
            "This account's first download is not finished. Import when it is, "
            "or messages your mail server already has would be uploaded again."
        )


@dataclass
class Job:
    report: Report
    stop: threading.Event
    thread: threading.Thread | None = None


class ImportJobs:
    """Imports run by the server, each in a thread of its own."""

    def __init__(self) -> None:
        self._jobs: dict[str, Job] = {}
        self._mutex = threading.Lock()

    def get(self, account_id: str) -> Job | None:
        with self._mutex:
            return self._jobs.get(account_id)

    def busy(self, svc: AccountService) -> bool:
        """Whether any process is importing into the account."""
        try:
            _lock(svc).close()
        except ImportBusy:
            return True
        return False

    def status(self, svc: AccountService) -> dict[str, Any]:
        """The running or the last import into an account, by any process."""
        job = self.get(svc.account.id)
        if job and job.thread and job.thread.is_alive():
            return job.report.to_dict()
        saved = svc.store.get_meta(_key(svc.account.id))
        report: dict[str, Any] = json.loads(saved) if saved else {"state": "idle"}
        if report["state"] == "running" and not self.busy(svc):
            # Its process is gone: a restart, or a killed command.
            report["state"] = "interrupted"
            report["whole"] = False
        return report

    def start(self, svc: AccountService, root: Path, name: str, kind: Kind | None = None) -> Job:
        account_id = svc.account.id
        check_ready(svc)
        source = scan(root, kind)
        importer = Importer(svc, source, name)
        importer.acquire()
        job = Job(report=importer.report, stop=importer.stop)
        job.thread = threading.Thread(target=importer.run, name=f"import-{account_id}", daemon=True)
        with self._mutex:
            self._jobs[account_id] = job
            job.thread.start()
        log.info("Importing %d messages (%s) into %s", source.messages, source.kind, account_id)
        return job

    def cancel(self, account_id: str, timeout: float = 60) -> bool:
        """Stop an account's import; True once it has stopped."""
        job = self.get(account_id)
        if job is None or job.thread is None:
            return True
        job.stop.set()
        job.thread.join(timeout)
        return not job.thread.is_alive()

    def forget(self, account_id: str) -> None:
        with self._mutex:
            self._jobs.pop(account_id, None)

    def stop(self) -> None:
        with self._mutex:
            ids = list(self._jobs)
        for account_id in ids:
            self.cancel(account_id, timeout=10)
