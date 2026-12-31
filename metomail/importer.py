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
  arrived becomes its INTERNALDATE. What is here is behind the server between
  two syncs: a message is looked for again when its turn comes.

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
import functools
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
from collections.abc import Callable, Collection, Iterator
from dataclasses import dataclass, field, fields
from datetime import UTC
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any, NamedTuple

from metomail.accounts import Account
from metomail.imap import message_id_of
from metomail.localstore import FilesBusy, deliver, own_files, show_what_opens
from metomail.maildir import ensure_database, reconcile, role_folder
from metomail.mbsync import (
    has_mail,
    has_synced,
    local_folder,
    local_part,
    nested_under_inbox,
)
from metomail.notmuch import NotmuchError, id_query, read_indexed
from metomail.sources import (
    BEFORE_FLAGS,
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
MAX_FOLDER = 230  # bytes; notmuch stops at a folder with a longer path
MAX_ID = 180  # notmuch keeps longer Message-IDs under a digest
MAX_NOTES = 50
MAX_PARTS = 100  # of a compressed file; pbzip2 makes one for every 900 kB
MAX_READ = 20_000  # files whose content is remembered while mail goes up
# A file changed this recently may still be being written (an export running
# into the import folder): it is tried again at the end, and if it is still
# being written then, waits for the next import rather than going in cut short
# and being remembered as imported.
SETTLE_SECONDS = 5.0
# Failures of the disk or the process, not of one message: these end an import.
_FATAL = {errno.ENOSPC, errno.EDQUOT, errno.EROFS, errno.EIO, errno.EMFILE, errno.ENFILE}

_HEADER_LINE = re.compile(rb"^[!-9;-~]+:")
_HEADER_END = re.compile(rb"\n(?![ \t])")
# A first line that ends in CR alone; not a CR that got into a subject.
_MAC_LINE = re.compile(rb"[^\r\n]*\r(?!\r*\n)(?=[!-9;-~]+:|[ \t\r])")
# The name of a file that an import stored in a local archive (_file_name).
_STORED = re.compile(r"^\d{10}\.(I[0-9a-f]{40})\.")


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
    raw = _mac_lines(raw)
    if raw.startswith(b"From "):  # an mbox separator line some tools leave in
        raw = _mac_lines(raw.split(b"\n", 1)[1]) if b"\n" in raw else b""
    lines = _split(raw)[0].splitlines()
    if not lines or not _HEADER_LINE.match(lines[0]):
        raise NotMail("not a mail message")
    names = {line.split(b":", 1)[0].strip().lower() for line in lines if _HEADER_LINE.match(line)}
    if not names & {b"from", b"date", b"subject", b"message-id", b"to"}:
        raise NotMail("not a mail message")
    return Message(raw, info.st_mtime)


def _unpack(raw: bytes) -> bytes:
    """A message as it was before Dovecot's compression plugin stored it."""
    new: Callable[[], Any]
    if raw.startswith(b"\x1f\x8b"):
        new = functools.partial(zlib.decompressobj, wbits=31)
    elif raw.startswith(b"BZh"):
        new = bz2.BZ2Decompressor
    elif raw.startswith(b"\x28\xb5\x2f\xfd"):
        try:
            new = importlib.import_module("compression.zstd").ZstdDecompressor
        except ImportError as exc:
            raise NotMail("compressed with zstd, which needs Python 3.14") from exc
    else:
        return raw
    parts: list[bytes] = []
    magic, size = raw[:2], 0
    while raw.startswith(magic) and len(parts) < MAX_PARTS:  # each after the other
        unpacker = new()
        try:
            parts.append(unpacker.decompress(raw, MAX_MESSAGE + 1 - size))
        except Exception as exc:  # each module has an error of its own
            raise NotMail("compressed, and damaged") from exc
        size += len(parts[-1])
        if size > MAX_MESSAGE:
            raise NotMail(f"larger than {MAX_MESSAGE // 1024 // 1024} MiB")
        if not unpacker.eof:
            raise NotMail("compressed, and cut short")
        raw = unpacker.unused_data
    if raw.strip(b"\0\r\n"):
        raise NotMail("compressed, and damaged")
    return b"".join(parts)


def _mac_lines(raw: bytes) -> bytes:
    """Mail with lines that end in CR alone, as old Mac programs ended them,
    also when a newer one added an LF below the first line: with LF."""
    # No re.sub: that takes 90 bytes for every CR, of which a file can have millions.
    return raw.replace(b"\r\n", b"\n").replace(b"\r", b"\n") if _MAC_LINE.match(raw) else raw


def _split(raw: bytes) -> tuple[bytes, bytes]:
    """A message's header and body."""
    m = re.search(rb"\r?\n\r?\n", raw)
    return (raw[: m.start()], raw[m.end() :]) if m else (raw, b"")


def digest(raw: bytes) -> str:
    """The same message whatever its line endings (Tuta writes CRLF, Maildirs LF)."""
    return "sha256:" + hashlib.sha256(raw.replace(b"\r\n", b"\n").rstrip()).hexdigest()


def _header(head: bytes, name: bytes) -> bytes:
    """A header's first value, unfolded; empty when there is none."""
    m = re.search(rb"^" + name + rb":", head, re.I | re.M)
    if not m:
        return b""
    end = _HEADER_END.search(head, m.end())
    return b" ".join(head[m.end() : end.start() if end else len(head)].split())


def header_of(raw: bytes, name: bytes) -> bytes:
    return _header(_split(raw)[0], name)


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
    if when is not None and when >= 0:
        return f"date:@{int(when)}..@{int(when)}"
    return ""


def _file_name(digest: str, folder: str) -> str:
    """What stands for a message from a source folder in the name of its file
    in a local archive; moved there or marked read, it keeps that."""
    return f"I{_sha1(f'{digest} {folder}'.encode())}"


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
        when = parsedate_to_datetime(value)
        # Without a zone it is UTC, as for notmuch, not this computer's time.
        return (when if when.tzinfo else when.replace(tzinfo=UTC)).timestamp()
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
    """The local folder for a folder of its own, named as mbsync names it, under
    INBOX on servers that keep every folder there. In a local archive, its name."""
    sep = account.separator or "/"
    names = [
        p if account.local else local_part(p.replace(sep, "_") if sep != "/" else p) for p in parts
    ]
    if nested_under_inbox(account) and names[0].upper() != "INBOX":
        names = ["INBOX", *names]
    if names[0].upper() == "INBOX":
        names[0] = "INBOX"
    name = "/".join(names)
    if account.local and len(name.encode()) > MAX_FOLDER:
        # The same one the next time, and not another long one's.
        mark = "~" + _sha1(name.encode())[:8]
        short = name.encode()[: MAX_FOLDER - len(mark)].decode(errors="ignore")
        name = "/".join(p.strip(" .") or "_" for p in short.split("/")) + mark
    return name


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


class Sought(NamedTuple):
    """What tells whether the account still has a message."""

    query: str  # finds it, or one with its Message-ID
    content: str
    date: float | None


class Later(NamedTuple):
    """A message to decide on when the whole source was seen."""

    folder: int  # by number, and the file's in it: there can be very many
    file: int
    digest: str
    copies: frozenset[str]  # other source folders it was imported from
    there: bool  # the account has this mail in this place, by content
    mail: Sought


_NOTHING: contextlib.AbstractContextManager[None] = contextlib.nullcontext()
# Places that count as different when asking whether the account has a message.
_APART = ("sent", "drafts", "trash", "spam")
_BIN = ("trash", "spam")


class Here:
    """What mail an account has here, by content, and in which place."""

    def __init__(self, svc: AccountService):
        self.svc = svc
        # The account's folders for what counts apart. Gmail keeps sent mail
        # and drafts in All Mail with the rest.
        apart = ("trash", "spam") if svc.account.topology == "allmail" else _APART
        self.apart = {destination(svc, SourceFolder("", r, ()))[0]: r for r in apart}
        # What the last sync with the mail server could not do: folders here
        # that parted from the server's (deleted there, or it is another
        # server), whose mail proves nothing.
        trouble = None if svc.account.local else svc.store.get_meta(f"partial:{svc.account.id}")
        state = json.loads(trouble) if trouble else {}
        self.parted: dict[str, float] = state.get("folders") or {}
        self.doubt: str = "" if self.parted else state.get("error", "")
        # By path; files do not change.
        self._read: dict[str, tuple[str, tuple[str | None, float | None]]] = {}

    def in_place(self, place: str) -> Callable[[str], bool]:
        """Whether a folder here counts for ``place``. One message for notmuch
        may be a file in Sent and one in the inbox: each counts for its own."""
        return lambda f: self.apart.get(f, "mail") == place and f not in self.parted

    def contents(
        self, queries: list[str], counts: Callable[[str], bool]
    ) -> dict[str, tuple[str | None, float | None]]:
        """The contents of the files the queries find in folders that count,
        with their Message-IDs and dates. Mail that another program flagged as
        deleted on a server does not count: it goes when that folder is
        emptied."""
        return {content: told for _, content, told in self._files(queries, counts)}

    def _files(
        self, queries: list[str], counts: Callable[[str], bool]
    ) -> Iterator[tuple[str, str, tuple[str | None, float | None]]]:
        mail_dir = self.svc.nm.mail_dir
        for i in range(0, len(queries), 50):
            files = self.svc.nm.search_files(" or ".join(queries[i : i + 50]), check=True)
            for name in files:
                path = Path(name)
                if not counts(os.path.relpath(path.parent.parent, mail_dir)):
                    continue
                if not self.svc.account.local and "T" in path.name.partition(":2,")[2]:
                    continue
                if not (name in self._read and path.exists()):
                    raw = read_indexed(path, mail_dir)
                    if raw is None:
                        continue
                    if len(self._read) >= MAX_READ:
                        self._read.clear()
                    self._read[name] = content_of(raw), (message_id_of(raw), _date(raw))
                yield _delivered_as(name), *self._read[name]

    def unproven(self, queries: list[str]) -> dict[str, set[str]]:
        """Which files with which contents are in folders that parted from the
        server's."""
        found: dict[str, set[str]] = {}
        if self.parted:
            for name, content, _ in self._files(queries, self.parted.__contains__):
                found.setdefault(content, set()).add(name)
        return found

    def has(self, raw: bytes, folder: str, unproven: Collection[str] = ()) -> bool:
        """Whether the account has this mail, in the same place as ``folder``,
        and on its server too as far as is known. Files that were ``unproven``
        still are: on another server, mbsync takes a message for the one here
        when it has its number and Message-ID."""
        if self.doubt or not (query := _query_for(raw)):
            return False
        content = content_of(raw)
        files = self._files([query], self.in_place(self.apart.get(folder, "mail")))
        return any(c == content and name not in unproven for name, c, _ in files)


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
        self._left_out: list[Sought] = []
        self._stored: list[str] = []  # in a local archive since it was indexed: queries
        self._here = Here(svc)
        self._parted, self._doubt = self._here.parted, self._here.doubt
        # Left out, with nothing to look them up by: their contents.
        self._blind: list[str] = []
        self._new: set[int] = set()  # contents this import brought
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
                with self._own_files():
                    self.svc.nm.new()  # what an import cut short left unindexed
            state = "done" if self._import() else "stopped"
        except FilesBusy:  # stopped while a sync had the files
            state = "stopped"
        except Exception as exc:
            report.error = shown(str(exc)) or type(exc).__name__
            log.exception("Import into %s failed", report.account)
        finally:
            if self._skipped > MAX_SKIPPED:
                report.note(f"…and {self._skipped - MAX_SKIPPED} more files skipped")
            try:
                self._finish()
            except FilesBusy:
                pass  # the sync that has the files indexes them when it is done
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
                with self._own_files():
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
            head = _split(message.raw)[0]
            if self.svc.account.local and not any(
                _header(head, name) for name in (b"from", b"to", b"subject")
            ):
                raise NotMail("no sender, recipient or subject: nothing could show it")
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
        unproven = self._unproven([item for _, item in items])
        for i, item in items:
            folders = known.get(item.digest, set())
            mark = hash((place, item.content))
            self._met.add(hash((item.digest, folder.name)))
            raw = item.message.raw
            mail = Sought(_query_for(raw), item.content, _date(raw))
            if folder.name in folders:
                self._there(mail)
                self._ours.add(mark)
            elif folders or item.content in contents:
                there = item.content in contents
                copies = frozenset(folders)
                later = Later(number, i, item.digest, copies, there, mail)
                self._later.append(later)
            elif self._put(folder, item, dest, record, unproven=unproven.get(item.content)):
                known.setdefault(item.digest, set()).add(folder.name)
                self._ours.add(mark)

    def _place(self, name: str) -> str:
        """Sent, Drafts, Trash and Spam count apart from everywhere else."""
        return name if name in self._here.apart.values() else "mail"

    def _there(self, mail: Sought) -> None:
        """Leave a message out: it is there, or was."""
        self.report.duplicates += 1
        if mail.query:
            self._left_out.append(mail)
        elif hash(mail.content) not in self._new:
            self._blind.append(mail.content)

    def _look(self) -> None:
        """See whether the account still has what was left out: nobody may take
        "already there" for an answer when it was deleted since."""
        if not self._left_out and not self._blind:
            return
        store, account = self.svc.store, self.report.account
        on_their_way: set[str] = set()
        if not self.svc.account.local:
            # Not in the index before the sync after their upload.
            fetched = float(store.get_meta(f"fetched:{account}") or 0)
            on_their_way = store.contents_on_their_way(account, fetched)
        elif self._since_index:
            self._index()
        blind = sum(content not in on_their_way for content in self._blind)
        if blind and self.svc.account.local:
            self.report.gone += self._gone_unseen()
        elif blind:
            self.report.complete = False
            self.report.note(
                f"{blind} messages without a usable Message-ID or date were imported before. "
                "Whether they are still here cannot be told."
            )
        left = [mail for mail in self._left_out if mail.content not in on_their_way]
        try:
            for i in range(0, len(left), 500):
                absent = self._missing(left[i : i + 500])
                if absent and self.svc.account.local:
                    # Or a sync moves it just now.
                    with self._own_files():
                        self.svc.nm.new()
                        absent = self._missing(absent)
                self.report.gone += len(absent)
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

    def _gone_unseen(self) -> int:
        """How many of the messages that nothing can look up are no longer in
        this archive, going by the names of their files."""
        there: set[str] = set()
        with self._own_files():
            for path, _, files in os.walk(self.svc.nm.mail_dir):
                if os.path.basename(path) in ("cur", "new"):
                    there.update(m[1] for f in files if (m := _STORED.match(f)))
        known = self.svc.store.imported_as(self.report.account, self._blind)
        return sum(
            not any(_file_name(*as_) in there for as_ in known.get(content, []))
            for content in self._blind
        )

    def _missing(self, left: list[Sought]) -> list[Sought]:
        """Which of these messages the account does not have. A shared
        Message-ID is no proof; a copy that the server changed on the way in
        is, when it has the date of this one and is not another message known
        by itself. Only what went up can have been changed, and not when it is
        here as it was, in a folder that no longer syncs."""
        here = self._here.contents([m.query for m in left], lambda f: f not in self._parted)
        absent = [mail for mail in left if mail.content not in here]
        if not absent:
            return []
        store, account = self.svc.store, self.report.account
        may_be = store.contents_sent(account, [mail.content for mail in absent])
        if self._parted:
            unseen = store.contents_out_of_sight(account, self._parted)
            self._unseen += sum(mail.content in unseen for mail in absent)
            absent = [mail for mail in absent if mail.content not in unseen]
            may_be -= set(self._here.contents([m.query for m in absent], self._parted.__contains__))
        others = store.imported_content(account, list(here))
        changed = {(_id(m), when) for c, (m, when) in here.items() if m and c not in others}
        return [m for m in absent if (m.query, m.date) not in changed or m.content not in may_be]

    def _late(self) -> bool:
        """Decide what had to wait until all of the source was seen."""
        if self._unsettled:
            self.stop.wait(SETTLE_SECONDS)
            for number in dict.fromkeys(n for n, _ in self._unsettled):
                dest, record = destination(self.svc, self.source.folders[number])
                files = [i for n, i in self._unsettled if n == number]
                for batch in self._batches(number, files, last=True):
                    with self._own_files():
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
            had = later.there and hash((place, later.mail.content)) not in self._ours
            wanted = not moved and not had
            again = self.svc.store.imported(self.report.account, [later.digest])
            if folder.name in again.get(later.digest, set()):
                self._there(later.mail)  # twice in one folder
            elif wanted:
                item = self._read(folder, later.folder, later.file, last=True)
                if item is not None:
                    self._put(folder, item, *destination(self.svc, folder), again=True)
            else:
                self._there(later.mail)
                if had and not self._doubt:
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
        try:
            return found | set(self._here.contents(queries, self._here.in_place(place)))
        except NotmuchError as exc:
            # Rather twice than not at all.
            log.warning("Cannot check for messages already there: %s", exc)
            return found

    def _unproven(self, items: list[Item]) -> dict[str, set[str]]:
        try:
            return self._here.unproven([q for i in items if (q := _query_for(i.message.raw))])
        except NotmuchError as exc:
            log.warning("Cannot check for messages of another server: %s", exc)
            return {}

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

    def _put(
        self,
        folder: SourceFolder,
        item: Item,
        dest: str,
        record: str | None,
        again: bool = False,
        unproven: Collection[str] | None = None,
    ) -> bool:
        """Store a message, or queue it for the server, and remember it;
        ``again`` when the account has the same mail and gets this one too,
        ``unproven`` the files here that have it, and may not be on the server."""
        raw, dig = item.message.raw, item.digest
        when = arrival(item.path, item.message, self.source.kind)
        upload = None
        try:
            if self.svc.account.local:
                # The name stands for this message from this folder, so one
                # stored before an import was killed is not stored again.
                stem = f"{int(when or 0):010d}.{_file_name(dig, folder.name)}"
                path = deliver(self.svc.nm.mail_dir, dest, raw, item.flags, stem)
                if when and path.exists():
                    os.utime(path, (when, when))
                if (query := _query_for(raw)).startswith("id:"):
                    self._stored.append(query)
            else:
                from metomail.actions import Actions

                flags = _flags_imap(item.flags)
                upload = Actions(self.svc).spool(
                    dest, raw, flags, record, when, (dig, folder.name), again
                )
                if unproven:
                    upload["unproven"] = sorted(unproven)
        except (OSError, ValueError) as exc:
            self._failed(folder, 1, exc)
            return False
        # Remembered at once, and with its upload: an import cut short here
        # neither repeats nor loses what it already stored.
        self.svc.store.mark_imported(self.report.account, dig, folder.name, item.content, upload)
        self._new.add(hash(item.content))
        self.report.imported += 1
        self.report.folders[dest] = self.report.folders.get(dest, 0) + 1
        self._since_index += 1
        return True

    def _index(self) -> None:
        """A local archive's new mail, for the web UI to show."""
        self._since_index = 0
        with self._own_files():
            self.svc.nm.new()
            show_what_opens(self.svc.nm, self._stored)
            self._stored.clear()
            reconcile(self.svc.nm, self.svc.account, full=False)
        self.svc.invalidate_counts()

    def _own_files(self) -> contextlib.AbstractContextManager[None]:
        account = self.svc.account
        if not account.local:
            return _NOTHING
        return own_files(self.svc.accounts.dir(account.id), self.stop.is_set)

    def _finish(self) -> None:
        if self.report.imported:
            if self.svc.account.local:
                self._index()
            # A local archive's sync tells the web UI to refresh the list and
            # the folders; an IMAP account's uploads go out with it.
            self.svc.kick()


def not_whole(svc: AccountService, why: str) -> None:
    """Take back that all of the last import is in: an upload came to nothing."""
    saved = svc.store.get_meta(_key(svc.account.id))
    if saved:
        report = json.loads(saved)
        report["whole"] = report["complete"] = False
        if why not in report["errors"]:
            report["errors"].append(why)
        svc.store.set_meta(_key(svc.account.id), json.dumps(report))


def _delivered_as(path: str) -> str:
    """The name mbsync gave a file here, without its number and flags."""
    return os.path.basename(path).partition(":2,")[0].partition(",U=")[0]


def _stem(name: str) -> str:
    """A Maildir file's name without its flags."""
    return re.split(BEFORE_FLAGS, name, maxsplit=1)[0]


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
