"""Importing mail from exports and backups.

Two kinds of source:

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
  spooled and queued as an ``APPEND``, the same queue that files Sent copies,
  so the server is written first and mbsync brings the messages down. The
  date it arrived becomes its INTERNALDATE.

The source is only read. Importing it again adds nothing twice: every message
imported into an account is remembered by a digest of its bytes (so mail
deleted after an import stays deleted), and a message whose Message-ID the
account already had is left out, separately for Sent and Drafts and for the
rest, so mail you sent yourself keeps both copies. Within one source, files
that differ are all kept even when they share a Message-ID: a message that
came both directly and through a mailing list is two deliveries, and the
archive keeps both, as the mailbox they came from did.

Everything in a source is treated as hostile: folder names are cleaned before
they become folders, symbolic links are never followed, and files that are too
large or do not look like mail are skipped.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import stat
import threading
import time
import unicodedata
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from metomail.accounts import Account
from metomail.imap import NAME_HINTS, decode_mutf7, encode_mutf7, message_id_of
from metomail.localstore import deliver, maildir_flags
from metomail.maildir import ensure_database, reconcile, role_folder
from metomail.mbsync import local_folder
from metomail.notmuch import NotmuchError, folder_query, id_query

if TYPE_CHECKING:
    from metomail.service import AccountService

log = logging.getLogger("metomail.importer")

Kind = Literal["tuta", "maildir"]
KINDS: tuple[Kind, ...] = ("tuta", "maildir")

MAX_MESSAGE = 64 * 1024 * 1024  # larger files are skipped, not read
MAX_DEPTH = 12  # folders nested deeper are not read
MAX_PART = 120  # characters of one folder name
CHUNK = 200
CHUNK_BYTES = 64 * 1024 * 1024  # a batch holds at most about this much mail in memory
INDEX_EVERY = 5000  # a large import into a local archive shows up as it goes
MAX_ERRORS = 20
# A file changed this recently may still be being written (an export running
# into the import folder): it waits for the next import rather than going in
# cut short and being remembered as imported.
SETTLE_SECONDS = 5.0

INBOX_HINTS = (
    "inbox",
    "gelen kutusu",
    "posteingang",
    "boîte de réception",
    "bandeja de entrada",
    "caixa de entrada",
    "postvak in",
    "posta in arrivo",
    "входящие",
    "odebrane",
    "indbakke",
    "inkorgen",
    "innboks",
    "saapuneet",
)
# Roles a source folder can be mapped to, and the names that mean them.
HINTS: dict[str, tuple[str, ...]] = {"inbox": INBOX_HINTS, **NAME_HINTS}

_TUTA_EXPORT = re.compile(r"^TutaExport[-_ ]", re.I)
_HEADER_LINE = re.compile(rb"^[!-9;-~]+:")
_TUTA_NAME = re.compile(r"^(\d{4})-(\d{2})-(\d{2})-(\d{2})h(\d{2})m(\d{2})s")
_UNSAFE = re.compile(r'[\x00-\x1f\x7f/\\"]')


class ImportError_(ValueError):
    """A source that cannot be imported (named so as not to shadow ImportError)."""


# --- reading a source -----------------------------------------------------------


@dataclass
class SourceFolder:
    label: str  # as found in the source, for reports
    role: str | None  # inbox, sent, drafts, trash, spam, archive; None for a folder of its own
    parts: tuple[str, ...]  # its name, for a folder of its own
    files: list[tuple[Path, str]] = field(default_factory=list)  # (file, Maildir flags)

    @property
    def name(self) -> str:
        return self.role or "/".join(self.parts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "role": self.role,
            "folder": "/".join(self.parts) if self.role is None else None,
            "messages": len(self.files),
        }


@dataclass
class Source:
    kind: Kind
    root: Path
    folders: list[SourceFolder]

    @property
    def messages(self) -> int:
        return sum(len(f.files) for f in self.folders)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "messages": self.messages,
            "folders": [f.to_dict() for f in self.folders],
        }


def _normal(name: str) -> str:
    # casefold() turns Turkish "İ" into "i" plus a combining dot: "İstenmeyen".
    return unicodedata.normalize("NFC", name).strip().casefold().replace("\u0307", "")


def role_for(name: str) -> str | None:
    """The role a folder name stands for ("Gönderilenler" → sent), or None."""
    key = _normal(name)
    if key == "inbox":
        return "inbox"
    for role, hints in HINTS.items():
        if key in hints:
            return role
    return None


def clean_part(name: str) -> str:
    """A folder name safe to become a folder: no separators, quotes, control
    characters, leading dots or names Maildir reserves."""
    name = _UNSAFE.sub("_", unicodedata.normalize("NFC", name)).strip()
    name = name.lstrip(".").strip()[:MAX_PART].strip()
    if not name or name.lower() in ("cur", "new", "tmp"):
        name = f"_{name}"
    return name


def _entries(path: Path) -> list[os.DirEntry[str]]:
    try:
        with os.scandir(path) as it:
            return sorted(it, key=lambda e: e.name)
    except OSError as exc:
        log.warning("Cannot read %s: %s", path, exc)
        return []


def _is_dir(entry: os.DirEntry[str]) -> bool:
    try:
        return entry.is_dir(follow_symlinks=False)
    except OSError:
        return False


def _is_file(entry: os.DirEntry[str]) -> bool:
    try:
        return entry.is_file(follow_symlinks=False)
    except OSError:
        return False


def is_maildir(path: Path) -> bool:
    return all((path / sub).is_dir() and not (path / sub).is_symlink() for sub in ("cur", "new"))


def _unwrap(root: Path) -> Path:
    """Step into a lone folder that holds everything (``backup/Maildir``,
    ``tuta/TutaExport-2026-12-21``), so its own name does not become a folder."""
    for _ in range(4):
        if is_maildir(root):
            return root
        entries = [e for e in _entries(root) if not e.name.startswith(".")]
        dirs = [e for e in entries if _is_dir(e)]
        if len(dirs) != 1 or any(_is_file(e) and e.name.lower().endswith(".eml") for e in entries):
            return root
        if any(e.name.startswith(".") and _is_dir(e) for e in _entries(root)):
            return root  # Maildir++ folders beside it: this is the mailbox
        if role_for(decode_mutf7(dirs[0].name)):
            return root  # an export of only the Sent folder is still Sent mail
        root = Path(dirs[0].path)
    return root


def detect(root: Path) -> Kind | None:
    """What kind of source ``root`` is, or None."""
    root = _unwrap(root)
    if is_maildir(root):
        return "maildir"
    seen_eml = False
    stack: list[tuple[Path, int]] = [(root, 0)]
    while stack:
        path, depth = stack.pop()
        for e in _entries(path):
            if _is_dir(e) and not e.name.startswith("."):
                if is_maildir(Path(e.path)):
                    return "maildir"
                if depth < 3:
                    stack.append((Path(e.path), depth + 1))
            elif _is_dir(e) and e.name not in (".", "..") and is_maildir(Path(e.path)):
                return "maildir"  # Maildir++ folder (.Sent) without a top-level INBOX
            elif not seen_eml and _is_file(e) and e.name.lower().endswith(".eml"):
                seen_eml = True
    return "tuta" if seen_eml else None


def scan(root: Path, kind: Kind | None = None) -> Source:
    """Read a source's folders and file names (not yet the files)."""
    if not root.is_dir() or root.is_symlink():
        raise ImportError_("The source is not a folder")
    found = kind or detect(root)
    if found is None:
        raise ImportError_("No .eml files or Maildir folders found there")
    if found not in KINDS:
        raise ImportError_(f"Unknown kind of source: {found}")
    base = _unwrap(root)
    folders = _scan_tuta(base) if found == "tuta" else _scan_maildir(base)
    return Source(found, base, [f for f in folders if f.files])


def _folder(
    folders: dict[tuple[str, ...], SourceFolder], parts: tuple[str, ...], label: str
) -> SourceFolder:
    """The source folder for a path of names: a role for a known top-level name."""
    cleaned = tuple(clean_part(p) for p in parts)
    if not cleaned:
        role: str | None = "inbox"
    elif len(cleaned) == 1:
        role = role_for(cleaned[0])
    else:
        role = None
    if role is None and cleaned and cleaned[0].upper() == "INBOX":
        cleaned = ("INBOX", *cleaned[1:])
    key = (role,) if role else ("", *cleaned)
    if key not in folders:
        folders[key] = SourceFolder(label=label or "(top level)", role=role, parts=cleaned)
    return folders[key]


def _scan_tuta(root: Path) -> list[SourceFolder]:
    folders: dict[tuple[str, ...], SourceFolder] = {}

    def walk(path: Path, parts: tuple[str, ...], depth: int) -> None:
        for e in _entries(path):
            if _is_dir(e):
                if depth >= MAX_DEPTH or e.name.startswith("."):
                    continue
                # Several exports side by side read as one: they overlap, and
                # what they share is imported once.
                inner = parts if not parts and _TUTA_EXPORT.match(e.name) else (*parts, e.name)
                walk(Path(e.path), inner, depth + 1)
            elif _is_file(e) and e.name.lower().endswith(".eml") and not e.name.startswith("."):
                folder = _folder(folders, parts, "/".join(parts))
                # The export says nothing of read state: all of it was read in Tuta.
                flags = "DS" if folder.role == "drafts" else "S"
                folder.files.append((Path(e.path), flags))

    walk(root, (), 0)
    return list(folders.values())


def _maildir_files(path: Path) -> list[tuple[Path, str]]:
    out: list[tuple[Path, str]] = []
    for sub in ("new", "cur"):
        for e in _entries(path / sub):
            if e.name.startswith(".") or not _is_file(e):
                continue
            flags = ""
            if sub == "cur":
                for marker in (":2,", ";2,", "!2,"):  # ";" and "!" where ":" is not allowed
                    if marker in e.name:
                        flags = maildir_flags(e.name.rsplit(marker, 1)[1])
                        break
            out.append((Path(e.path), flags))
    return out


def _scan_maildir(root: Path) -> list[SourceFolder]:
    folders: dict[tuple[str, ...], SourceFolder] = {}

    def add(path: Path, parts: tuple[str, ...], label: str) -> None:
        files = _maildir_files(path)
        if files:
            _folder(folders, parts, label).files.extend(files)

    def walk_fs(path: Path, parts: tuple[str, ...], depth: int) -> None:
        if is_maildir(path):
            add(path, parts, "/".join(parts))
        if depth >= MAX_DEPTH:
            return
        for e in _entries(path):
            if _is_dir(e) and not e.name.startswith(".") and e.name not in ("cur", "new", "tmp"):
                walk_fs(Path(e.path), (*parts, decode_mutf7(e.name)), depth + 1)

    if is_maildir(root):
        add(root, (), "INBOX")
    for e in _entries(root):
        if not _is_dir(e) or e.name in ("cur", "new", "tmp", ".", ".."):
            continue
        if e.name.startswith("."):
            # Maildir++: ".Work.Projects" is Work/Projects; Courier also puts
            # an "INBOX." in front of every folder.
            if not is_maildir(Path(e.path)):
                continue
            parts = tuple(decode_mutf7(p) for p in e.name[1:].split("."))
            if len(parts) > 1 and parts[0].upper() == "INBOX":
                parts = parts[1:]
            add(Path(e.path), parts, "/".join(parts))
        else:
            walk_fs(Path(e.path), (decode_mutf7(e.name),), 1)
    return list(folders.values())


def list_sources(directory: Path) -> list[dict[str, Any]]:
    """The sources waiting in the import directory, for the web UI."""
    out: list[dict[str, Any]] = []
    if not directory.is_dir():
        return out
    for e in _entries(directory):
        if e.name.startswith(".") or not _is_dir(e):
            continue
        try:
            source = scan(Path(e.path))
        except ImportError_:
            out.append({"name": e.name, "kind": None, "messages": 0, "folders": []})
            continue
        out.append({"name": e.name, **source.to_dict()})
    return out


def resolve_source(directory: Path, name: str) -> Path:
    """A source the web UI may import: a folder directly inside the import
    directory, reached without symbolic links."""
    if (
        not name
        or name in (".", "..")
        or name.startswith(".")
        or "/" in name
        or "\\" in name
        or "\0" in name
    ):
        raise ImportError_("Not a source in the import folder")
    path = directory / name
    if path.is_symlink() or not path.is_dir():
        raise ImportError_("Not a source in the import folder")
    if not path.resolve().is_relative_to(directory.resolve()):
        raise ImportError_("Not a source in the import folder")
    return path


# --- reading a message ------------------------------------------------------------


class Unsettled(Exception):
    """A file still being written."""


def read_message(path: Path) -> bytes | None:
    """A message file's bytes, or None when it is no message to import: too
    large, unreadable, a link, or without a mail header. Raises ``Unsettled``
    for a file changed in the last few seconds."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size == 0 or info.st_size > MAX_MESSAGE:
            return None
        if 0 <= time.time() - info.st_mtime < SETTLE_SECONDS:
            raise Unsettled(path.name)
        with os.fdopen(fd, "rb", closefd=False) as f:
            raw = f.read(MAX_MESSAGE + 1)
    except OSError:
        return None
    finally:
        os.close(fd)
    if len(raw) > MAX_MESSAGE:
        return None
    if raw.startswith(b"From "):  # an mbox separator line some tools leave in
        raw = raw.split(b"\n", 1)[1] if b"\n" in raw else b""
    head = re.split(rb"\r?\n\r?\n", raw[:65536], maxsplit=1)[0]
    lines = head.splitlines()
    if not lines or not _HEADER_LINE.match(lines[0]):
        return None
    names = {line.split(b":", 1)[0].strip().lower() for line in lines if _HEADER_LINE.match(line)}
    if not names & {b"from", b"date", b"subject", b"message-id", b"to"}:
        return None
    return raw


def digest(raw: bytes) -> str:
    """The same message whatever its line endings (Tuta writes CRLF, Maildirs LF)."""
    return "sha256:" + hashlib.sha256(raw.replace(b"\r\n", b"\n").rstrip()).hexdigest()


def arrival(path: Path, raw: bytes, kind: Kind) -> float | None:
    """When a message arrived: a Maildir file's time (Dovecot keeps it there);
    for an export, the date in Tuta's file name, else the Date header. None
    for a time before 1970 or in the future, which a server may refuse."""
    when = _arrival(path, raw, kind)
    if when is None or not 86400 <= when <= time.time() + 86400:
        return None
    return when


def _arrival(path: Path, raw: bytes, kind: Kind) -> float | None:
    if kind == "maildir":
        try:
            return path.stat().st_mtime
        except OSError:
            return None
    m = _TUTA_NAME.match(path.name)
    if m:
        try:
            year, month, day, hour, minute, second = (int(g) for g in m.groups())
            return time.mktime((year, month, day, hour, minute, second, 0, 0, -1))
        except (OverflowError, ValueError):
            pass
    head = re.split(rb"\r?\n\r?\n", raw[:65536], maxsplit=1)[0]
    m2 = re.search(rb"^date:[ \t]*(.+(?:\r?\n[ \t].*)*)", head, re.I | re.M)
    if m2:
        try:
            value = re.sub(rb"\s+", b" ", m2.group(1)).decode("ascii", "replace")
            return parsedate_to_datetime(value).timestamp()
        except (TypeError, ValueError, IndexError, OverflowError):
            return None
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
    names = [encode_mutf7(p.replace(sep, "_") if sep != "/" else p) for p in parts]
    nested = any(
        r != "inbox" and f.upper().startswith("INBOX" + sep) for r, f in account.roles.items()
    )
    if nested and names[0].upper() != "INBOX":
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
    state: str = "running"  # running | done | stopped | error
    done: int = 0  # files looked at
    imported: int = 0
    duplicates: int = 0
    skipped: int = 0  # not mail, too large, unreadable
    unsettled: int = 0  # still being written; left for the next import
    queued: bool = False  # uploads wait in the account's queue (IMAP accounts)
    folders: dict[str, int] = field(default_factory=dict)  # destination -> imported
    errors: list[str] = field(default_factory=list)
    error: str = ""
    started: float = field(default_factory=time.time)
    finished: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "account": self.account,
            "source": self.source,
            "kind": self.kind,
            "state": self.state,
            "total": self.total,
            "done": self.done,
            "imported": self.imported,
            "duplicates": self.duplicates,
            "skipped": self.skipped,
            "unsettled": self.unsettled,
            "queued": self.queued,
            "folders": dict(self.folders),
            "errors": list(self.errors),
            "error": self.error,
            "started": self.started,
            "finished": self.finished,
        }

    def note(self, message: str) -> None:
        if len(self.errors) < MAX_ERRORS:
            self.errors.append(message)


# A message read from a source: (file, Maildir flags, bytes, digest, Message-ID).
Item = tuple[Path, str, bytes, str, str | None]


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
            source=name or source.root.name,
            kind=source.kind,
            total=source.messages,
            queued=not svc.account.local,
        )
        # (sent side, Message-ID) of what this run imported: not "already there".
        self._mine: set[tuple[bool, str]] = set()
        self._since_index = 0
        # Sent and Drafts, also the fallback names a server without them gets.
        sides = [role_folder(svc.account, r) for r in ("sent", "drafts")]
        sides += [destination(svc, SourceFolder("", r, ()))[0] for r in ("sent", "drafts")]
        self._sent_side = sorted({f for f in sides if f})

    def run(self) -> Report:
        report = self.report
        try:
            ensure_database(self.svc.nm)
            for folder in self.source.folders:
                dest, record = destination(self.svc, folder)
                sent_side = dest in self._sent_side
                for batch in self._batches(folder.files):
                    if self.stop.is_set():
                        report.state = "stopped"
                        return report
                    self._batch(batch, dest, record, sent_side)
                    if self.on_progress:
                        self.on_progress(report)
                if self.stop.is_set():
                    report.state = "stopped"
                    return report
            report.state = "done"
            return report
        except Exception as exc:
            report.state, report.error = "error", str(exc) or type(exc).__name__
            log.exception("Import into %s failed", report.account)
            return report
        finally:
            try:
                self._finish()
            except (NotmuchError, OSError) as exc:
                report.note(f"Indexing failed: {exc}")
            report.finished = time.time()

    def _batches(self, files: list[tuple[Path, str]]) -> Iterator[list[Item]]:
        """The messages of a folder, read a batch at a time: at most CHUNK of
        them, and about CHUNK_BYTES, so a backup of large messages never
        holds gigabytes in memory."""
        report = self.report
        batch: list[Item] = []
        size = 0
        for path, flags in files:
            if self.stop.is_set():
                break
            report.done += 1
            try:
                raw = read_message(path)
            except Unsettled:
                report.unsettled += 1
                continue
            if raw is None:
                report.skipped += 1
                report.note(f"Skipped {path.name}: not a mail message, too large or unreadable")
                continue
            batch.append((path, flags, raw, digest(raw), message_id_of(raw)))
            size += len(raw)
            if len(batch) >= CHUNK or size >= CHUNK_BYTES:
                yield batch
                batch, size = [], 0
        if batch:
            yield batch

    def _batch(self, items: list[Item], dest: str, record: str | None, sent_side: bool) -> None:
        report, store, account = self.report, self.svc.store, self.svc.account
        known = store.imported(account.id, [d for *_, d, _ in items])
        present = self._present([mid for *_, mid in items if mid], sent_side)
        for path, flags, raw, dig, mid in items:
            key = (sent_side, mid or "")
            if dig in known or (mid and mid in present and key not in self._mine):
                report.duplicates += 1
                continue
            self._put(dest, record, raw, flags, dig, arrival(path, raw, self.source.kind))
            # Remembered at once: an import cut short here neither repeats nor
            # loses what it already stored.
            store.mark_imported(account.id, [dig])
            known.add(dig)
            if mid:
                self._mine.add(key)
            report.imported += 1
            report.folders[dest] = report.folders.get(dest, 0) + 1
            self._since_index += 1
        if account.local and self._since_index >= INDEX_EVERY:
            try:
                self._index()
            except NotmuchError as exc:  # busy with a sync; the end indexes anyway
                log.warning("Indexing during the import into %s failed: %s", account.id, exc)

    def _present(self, mids: list[str], sent_side: bool) -> set[str]:
        """Which Message-IDs the account already has, on the same side (Sent and
        Drafts, or the rest)."""
        side = " or ".join(folder_query(f) for f in self._sent_side)
        checked: list[str] = []
        queries: list[str] = []
        for mid in mids:
            try:
                q = id_query(mid)
            except ValueError:
                continue
            if side:
                q = f"{q} and ({side})" if sent_side else f"{q} and not ({side})"
            checked.append(mid)
            queries.append(q)
        try:
            counts = self.svc.nm.count_batch(queries, include_excluded=True)
        except (NotmuchError, ValueError) as exc:
            log.warning("Cannot check for messages already there: %s", exc)
            return set()
        return {mid for mid, n in zip(checked, counts, strict=False) if n}

    def _put(
        self,
        dest: str,
        record: str | None,
        raw: bytes,
        flags: str,
        dig: str,
        date: float | None,
    ) -> None:
        if self.svc.account.local:
            path = deliver(self.svc.nm.mail_dir, dest, raw, flags)
            if date:
                os.utime(path, (date, date))
        else:
            from metomail.actions import Actions

            Actions(self.svc).queue_file(
                dest, raw, _flags_imap(flags), date, record_role=record, same_size=True, digest=dig
            )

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


# --- imports run by the server ----------------------------------------------------


class ImportBusy(RuntimeError):
    pass


@dataclass
class Job:
    report: Report
    stop: threading.Event
    thread: threading.Thread | None = None


class ImportJobs:
    """At most one import per account, in a thread of its own."""

    def __init__(self) -> None:
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()

    def get(self, account_id: str) -> Job | None:
        with self._lock:
            return self._jobs.get(account_id)

    def start(self, svc: AccountService, root: Path, name: str, kind: Kind | None = None) -> Job:
        account_id = svc.account.id
        source = scan(root, kind)
        with self._lock:
            job = self._jobs.get(account_id)
            if job and job.thread and job.thread.is_alive():
                raise ImportBusy("An import into this account is already running")
            importer = Importer(svc, source, name)
            job = Job(report=importer.report, stop=importer.stop)
            job.thread = threading.Thread(
                target=importer.run, name=f"import-{account_id}", daemon=True
            )
            self._jobs[account_id] = job
            job.thread.start()
        log.info("Importing %d messages (%s) into %s", source.messages, source.kind, account_id)
        return job

    def cancel(self, account_id: str, timeout: float = 60) -> bool:
        """Stop an account's import; True once it has stopped."""
        with self._lock:
            job = self._jobs.get(account_id)
        if job is None or job.thread is None:
            return True
        job.stop.set()
        job.thread.join(timeout)
        return not job.thread.is_alive()

    def forget(self, account_id: str) -> None:
        with self._lock:
            self._jobs.pop(account_id, None)

    def stop(self) -> None:
        with self._lock:
            ids = list(self._jobs)
        for account_id in ids:
            self.cancel(account_id, timeout=10)
