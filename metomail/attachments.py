"""Searching inside attached documents: PDF, Word, Excel, PowerPoint, OpenDocument.

notmuch indexes the text of a message and the names of its attachments, not
what is in them. So each account has a second, small index beside notmuch's:
``accounts/<id>/attachments.db``, with the text of every attached document and
the messages it came with. It is made from the mail and can be made again from
it: deleting the file loses nothing.

*Filling it* is the work of one background thread for all accounts
(``AttachmentReader``). After a sync it asks notmuch which messages with such a
document are new, and has ``metomail.extract`` read them, one at a time, in a
process that can do nothing but read: documents are the sender's.

*Searching* stays notmuch's work. ``metomail.query`` asks here for every word
of a search, and where a document has the word, adds the document's messages to
it: ``invoice`` becomes ``(invoice OR id:… OR id:…)``. Dates, labels, NOT, OR
and the order of the list mean what they always did.
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import json
import logging
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import unicodedata
import zlib
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from metomail.notmuch import Notmuch, NotmuchError, can_name, current_file, id_query

if TYPE_CHECKING:
    from metomail.service import AccountService

log = logging.getLogger("metomail.attachments")

# Messages that may have a document metomail.extract can read. Many senders
# call everything application/octet-stream, and then only the name tells.
_TYPES = [
    *("pdf", "openxmlformats", "opendocument", "macroenabled"),
    *("msword", "application/vnd.ms-excel", "application/vnd.ms-powerpoint"),
    "application/octet-stream",  # notmuch has a name only if it says "attachment"
]
_ENDINGS = [
    *("pdf", "docx", "docm", "dotx", "xlsx", "xlsm", "xltx", "pptx", "pptm", "ppsx"),
    *("odt", "ods", "odp", "ott", "ots", "otp", "doc", "dot", "xls", "xlt", "ppt", "pps"),
]
WITH_DOCUMENTS = " or ".join(
    [*(f"mimetype:{kind}" for kind in _TYPES), *(f"attachment:{end}" for end in _ENDINGS)]
)

# What became of a document: metomail.extract explains them.
TEXT, SCANNED, LOCKED, OLD, TOOLONG, FAILED = STATES = (
    *("text", "scanned", "locked", "old", "toolong", "failed"),
)

# Raise it when metomail.extract reads more than before: everything is read anew.
VERSION = 1
# Mail needs the disk more than this index does.
ROOM = 1 << 30
MAX_NAME = 200
MAX_TEXT, MAX_DOCUMENTS = 2_000_000, 200  # as in metomail.extract
TURN = 200  # messages of one account before another one that waits
# Seconds for the answer about one message. The program itself gives up after
# five minutes; this is for when it cannot.
ANSWER_WITHIN = 600
# A message is read again when that did not end as it should, for want of
# memory or time; so often in all, with this many seconds between.
TRIES, LATER = 3, 600
# Different files of one message (it is known by its Message-ID alone).
MAX_FILES = 10
LONG_SEARCH = 3600  # seconds for a search through a whole mailbox

_SCHEMA = f"""
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
-- Messages that were looked at, also those without any document after all.
-- "files": which were read, by their sizes, as names change. "tries": how often
-- it was tried in vain, and "last" when; 0 when there is nothing left to do.
CREATE TABLE message (
    id INTEGER PRIMARY KEY, mid TEXT NOT NULL UNIQUE, files TEXT NOT NULL,
    tries INTEGER NOT NULL, last REAL NOT NULL
);
CREATE INDEX message_tries ON message (tries) WHERE tries > 0;
-- One row for what several messages have. "text" is compressed.
CREATE TABLE document (
    id INTEGER PRIMARY KEY, digest BLOB NOT NULL UNIQUE, state TEXT NOT NULL,
    cut INTEGER NOT NULL, text BLOB NOT NULL
);
CREATE TABLE attached (
    message INTEGER NOT NULL, document INTEGER NOT NULL, name TEXT NOT NULL,
    PRIMARY KEY (message, document, name)
) WITHOUT ROWID;
CREATE INDEX attached_document ON attached (document);
-- Words as they are, for "phrases" and word*, and by their English stem, for
-- the others: what notmuch does with the text of messages.
CREATE VIRTUAL TABLE words USING fts5(
    text, content='', tokenize="unicode61 remove_diacritics 2");
CREATE VIRTUAL TABLE stems USING fts5(
    text, content='', tokenize="porter unicode61 remove_diacritics 2");
PRAGMA user_version = {VERSION};
"""
_INDEXES = ("words", "stems")

# Letters that are no letter with a mark, so that no tokenizer makes them plain.
# Without the first two "FATURASI" would not be found by "faturası".
_ALIKE = str.maketrans(
    {"ı": "i", "İ": "i", "ł": "l", "Ł": "l", "ø": "o", "Ø": "o", "đ": "d", "Đ": "d"}
    | {"ß": "ss", "ẞ": "ss", "æ": "ae", "Æ": "ae", "œ": "oe", "Œ": "oe"}
)


@contextlib.contextmanager
def _damage_told() -> Iterator[None]:
    """SQLite has several answers to a damaged file: make them one. Any other
    error is none, or a mistake of ours would have all read again, for ever."""
    try:
        yield
    except (sqlite3.Error, UnicodeDecodeError) as exc:
        if type(exc) is not sqlite3.DatabaseError and (
            isinstance(exc, (sqlite3.IntegrityError, UnicodeDecodeError))
            or any(said in str(exc) for said in ("decode to UTF-8", "fts5 file format"))
        ):
            raise sqlite3.DatabaseError(str(exc)) from exc
        raise


@dataclass(frozen=True)
class Document:
    name: str
    state: str
    text: str = ""
    cut: bool = False  # only the beginning of it was read


@dataclass
class _Todo:
    """What a look at an account has found, until all of it is done."""

    until: str  # the state of notmuch's index that this is for
    new: list[str] = field(default_factory=list)  # not read yet, the next one last
    # Read before, and something about them has changed since. Mostly they were
    # only moved or marked.
    changed: list[str] = field(default_factory=list)
    off: int = 0  # how many more are to be tried again, but not now


@dataclass(frozen=True)
class _Known:
    """What is noted about a message."""

    files: str
    tries: int
    last: float

    @property
    def waits(self) -> bool:
        """It is to be tried again, but not yet. (The clock may have been set.)"""
        return self.tries > 0 and 0 <= time.time() - self.last < LATER


def _clean(text: str) -> str:
    """Text that SQLite takes."""
    return text.encode("utf-8", "replace").decode("utf-8").replace("\x00", "")


class AttachmentText:
    """The index of one account. A connection for each use: searches come from
    many threads while the reader writes."""

    def __init__(self, path: Path):
        self.path = path
        self.unreadable = ""  # why no document can be read on this computer
        # While documents are being read: messages left, of how many. They stay
        # when the reading stops, and then "stopped" says why.
        self.left = self.total = 0
        self.stopped = ""
        self.looking = False  # new mail is being looked through, or soon will be
        # Every document has been read, or been given up; None: to be looked up.
        self._through: bool | None = None
        self._damaged = False
        self._compared = False  # with all that notmuch has, since the start
        self._todo: _Todo | None = None
        self.mend: Callable[[], None] = lambda: None  # asks for a look, when it is damaged

    def unsearched(self) -> dict[str, Any] | None:
        """What a search can miss by now, as not all documents have been read."""
        if self.unreadable:
            return None  # and never will be
        if self._through is None and self.path.exists():
            with contextlib.suppress(sqlite3.Error):
                open_ = self._get("open") or self.to_try_again()
                self._through = bool(self._get("until")) and not open_
        if self._through and not self.left and not self.stopped:
            return None
        return {"left": self.left, "total": self.total, "stopped": self.stopped}

    @contextlib.contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        """A connection, and a transaction on it."""
        db = sqlite3.connect(self.path, timeout=30)
        try:
            with _damage_told(), db:
                db.execute("PRAGMA synchronous = NORMAL")
                yield db
        finally:
            db.close()

    @contextlib.contextmanager
    def held(self) -> Iterator[None]:
        """Keep the file open meanwhile: when the last connection closes, SQLite
        copies all that is new into it, which took most of the time for a message."""
        db = sqlite3.connect(self.path, timeout=30)
        try:
            with _damage_told():
                db.execute("SELECT count(*) FROM meta").fetchone()
            yield
        finally:
            db.close()

    def prepare(self) -> None:
        """Make the file if there is none of this version."""
        if self.path.exists() and not self._damaged:
            with self._db() as db:
                if db.execute("PRAGMA user_version").fetchone()[0] == VERSION:
                    return
        self.begin_anew()

    def begin_anew(self) -> None:
        self._through = False
        for suffix in ("", "-wal", "-shm"):
            self.path.with_name(self.path.name + suffix).unlink(missing_ok=True)
        self.path.touch(mode=0o600)
        with self._db() as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript(_SCHEMA)
        self._damaged = False
        self._todo = None

    def _broken(self, why: object) -> None:
        """Seen by a search: the next look makes the index anew."""
        if not self._damaged:
            log.warning("The index of attachments is damaged, and is made anew: %s", why)
            self._damaged, self._through = True, False
            self.mend()

    # --- searching ------------------------------------------------------------

    def find(self, words: str, exact: bool = False) -> list[tuple[str, str]]:
        """(Message-ID, file name) of every document with these words, one
        after the other. ``exact``: as they are written, not by their stem."""
        if not self.path.exists():
            if self._through:  # somebody has deleted it
                self._broken("it is gone")
            return []
        words = unicodedata.normalize("NFKC", _clean(words))
        begins = words.endswith("*")
        index = "words" if exact or begins else "stems"
        match = '"' + words.translate(_ALIKE).replace('"', " ") + '"' + "*" * begins
        try:
            with self._db() as db:
                return db.execute(
                    f"SELECT mid, name FROM {index}"  # noqa: S608  (one of two)
                    f" JOIN attached ON attached.document = {index}.rowid"
                    " JOIN message ON message.id = attached.message"
                    f" WHERE {index} MATCH ?",
                    (match,),
                ).fetchall()
        except sqlite3.Error as exc:  # the messages themselves can be searched
            if type(exc) is not sqlite3.DatabaseError:
                log.warning("Cannot search in attachments: %s", exc)
            else:
                self._broken(exc)
            return []

    def counts(self) -> dict[str, int]:
        """How many attached documents are in which state."""
        found = dict.fromkeys(STATES, 0)
        if self.path.exists():
            with contextlib.suppress(sqlite3.Error), self._db() as db:
                found |= db.execute(
                    "SELECT state, count(*) FROM attached"
                    " JOIN document ON document.id = attached.document GROUP BY state"
                ).fetchall()
        return found

    # --- filling --------------------------------------------------------------

    def add(self, mid: str, documents: Iterable[Document], files: str = "", tries: int = 0) -> None:
        """Note that a message was looked at, and what was in it. ``tries``:
        it was not all read, for the so-manieth time."""
        with self._db() as db:
            self._remove(db, mid)
            message = db.execute(
                "INSERT INTO message (mid, files, tries, last) VALUES (?, ?, ?, ?)",
                (mid, files, tries, time.time()),
            ).lastrowid
            for document in documents:
                name = "".join(c for c in _clean(document.name[:1000]) if c.isprintable())
                db.execute(
                    "INSERT OR IGNORE INTO attached VALUES (?, ?, ?)",
                    (message, self._document(db, document), name[:MAX_NAME]),
                )

    def put_off(self, mid: str, files: str, tries: int) -> None:
        """Note that nothing could be read. What was known about it stays."""
        with self._db() as db:
            db.execute(
                "INSERT INTO message (mid, files, tries, last) VALUES (?, ?, ?, ?)"
                " ON CONFLICT (mid) DO UPDATE"
                " SET files = excluded.files, tries = excluded.tries, last = excluded.last",
                (mid, files, tries, time.time()),
            )

    @staticmethod
    def _document(db: sqlite3.Connection, document: Document) -> int:
        text = _clean(document.text)
        about = f"{document.state} {document.cut:d} "
        digest = hashlib.sha256((about + text).encode()).digest()
        known = db.execute("SELECT id FROM document WHERE digest = ?", (digest,)).fetchone()
        if known:
            return int(known[0])
        packed = zlib.compress(text.encode(), 6)
        added = db.execute(
            "INSERT INTO document (digest, state, cut, text) VALUES (?, ?, ?, ?)",
            (digest, document.state, document.cut, packed),
        ).lastrowid
        assert added is not None  # noqa: S101
        for index in _INDEXES if text else ():
            db.execute(
                f"INSERT INTO {index} (rowid, text) VALUES (?, ?)",  # noqa: S608
                (added, text.translate(_ALIKE)),
            )
        return added

    def remove(self, mids: Iterable[str], leave: Callable[[], bool] = lambda: False) -> None:
        rest = list(mids)
        while rest and not leave():
            with self._db() as db:
                for mid in rest[:50]:
                    self._remove(db, mid)
            del rest[:50]

    @staticmethod
    def _remove(db: sqlite3.Connection, mid: str) -> None:
        found = db.execute("SELECT id FROM message WHERE mid = ?", (mid,)).fetchone()
        if not found:
            return
        held = db.execute("SELECT DISTINCT document FROM attached WHERE message = ?", found)
        documents = held.fetchall()
        db.execute("DELETE FROM attached WHERE message = ?", found)
        db.execute("DELETE FROM message WHERE id = ?", found)
        for document in documents:
            if db.execute("SELECT 1 FROM attached WHERE document = ?", document).fetchone():
                continue
            try:
                row = db.execute("SELECT text FROM document WHERE id = ?", document).fetchone()
                text = zlib.decompress(row[0]).decode()
            except (TypeError, ValueError, zlib.error) as exc:  # SQLite has no checksums
                raise sqlite3.DatabaseError(f"a document's text is damaged: {exc}") from exc
            if text:
                for index in _INDEXES:  # an index without the text has to be told it
                    db.execute(
                        f"INSERT INTO {index} ({index}, rowid, text)"  # noqa: S608
                        " VALUES ('delete', ?, ?)",
                        (*document, text.translate(_ALIKE)),
                    )
            db.execute("DELETE FROM document WHERE id = ?", document)

    def _seen(self) -> set[str]:
        with self._db() as db:
            return {mid for (mid,) in db.execute("SELECT mid FROM message")}

    def known(self, mid: str) -> _Known | None:
        with self._db() as db:
            row = db.execute("SELECT files, tries, last FROM message WHERE mid = ?", (mid,))
            found = row.fetchone()
        return _Known(*found) if found else None

    def to_try_again(self) -> dict[str, _Known]:
        with self._db() as db:
            rows = db.execute("SELECT mid, files, tries, last FROM message WHERE tries > 0")
            return {mid: _Known(*row) for mid, *row in rows}

    def _get(self, key: str) -> str:
        with self._db() as db:
            row = db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else ""

    def _set(self, key: str, value: str) -> None:
        with self._db() as db:
            db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, value))

    def news(self, nm: Notmuch) -> _Todo:
        """Messages to look at, with those that an earlier look has left. Call
        ``settle`` when they are done."""
        todo = self._todo
        until = todo.until if todo else self._get("until")
        out = nm.text("count", "--lastmod", "--exclude=false", "--", "*", check=True)
        _, uuid, revision = out.split()
        now = f"{uuid} {revision}"
        found: list[str] = []
        if until != now:
            query, (before, _, since) = f"({WITH_DOCUMENTS})", until.partition(" ")
            if before == uuid:
                query += f" and lastmod:{since}..{revision}"
            else:
                todo = None
            found = _messages(nm, query)[::-1]
        seen = self._seen()
        if todo is None:
            again = self.to_try_again()
            due = [mid for mid, known in again.items() if not known.waits]
            todo = self._todo = _Todo(now, due, off=len(again) - len(due))
        todo.until = now
        known = {*todo.new, *todo.changed}
        todo.new += [mid for mid in found if mid not in known and mid not in seen]
        todo.changed += [mid for mid in found if mid not in known and mid in seen]
        if todo.new:  # after a restart it is known that something is missing
            self._set("open", "yes")
        return todo

    def settle(self, nm: Notmuch, whole: bool, leave: Callable[[], bool]) -> bool:
        """All there was to do is done. False if something was missed, which is
        to do now. ``whole``: notmuch has all mail, so what it does not have is
        gone, and is forgotten here (notmuch counts no revision for that)."""
        todo = self._todo
        assert todo is not None  # noqa: S101
        if whole:
            seen = self._seen()
            query = f"({WITH_DOCUMENTS})"
            count = int(nm.text("count", "--exclude=false", "--", query, check=True))
            # Some messages have an id that no query can name: notmuch counts them, too.
            unnamed = int(self._get("unnamed") or 0)
            if not self._compared or count - unnamed != len(seen):
                there = _messages(nm, query)
                self.remove(seen.difference(there), leave)
                todo.new = [mid for mid in reversed(there) if mid not in seen]
                if todo.new or leave():
                    return False
                self._set("unnamed", str(count - len(there)))
                self._compared = True
        self._set("until", todo.until)
        self._set("open", "")
        self._todo, self._through = None, not self._damaged
        return True


def _messages(nm: Notmuch, query: str) -> list[str]:
    """Message-IDs, newest first. An error is one, and never "no messages"."""
    args = ("search", "--format=json", "--output=messages", "--exclude=false", "--", query)
    found = nm.json(*args, check=True, timeout=LONG_SEARCH)
    return [mid for mid in found if can_name(mid)]


def _by_size(files: list[str], mail_dir: Path) -> dict[int, Path]:
    """The files of one message that are there. Copies of one (in a folder
    each, or as Gmail has them) have one size; a draft and the mail that it
    became have not, as a rule, and also share their Message-ID."""
    found: dict[int, Path] = {}
    for file in files:
        with contextlib.suppress(OSError):
            if path := current_file(Path(file), mail_dir):
                found.setdefault(path.stat().st_size, path)
    return dict(sorted(found.items(), reverse=True)[:MAX_FILES])


# --- reading ------------------------------------------------------------------


class Unreadable(Exception):
    """Documents cannot be read on this computer."""


class NoRoom(Exception):
    """Mail needs what is left of the disk."""


class _Program:
    """metomail.extract, running."""

    def __init__(self) -> None:
        program = Path(__file__).with_name("extract.py")
        spec = importlib.util.find_spec("pypdfium2")
        where = [str(Path(spec.origin).parents[1])] if spec and spec.origin else []
        self._proc = subprocess.Popen(
            [sys.executable, "-I", str(program), *where],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={"LC_ALL": "C.UTF-8"},
            cwd="/",
        )
        assert self._proc.stdin and self._proc.stdout  # noqa: S101
        self._in, self._out = self._proc.stdin, self._proc.stdout

    def wait_ready(self) -> None:
        said = self._out.readline().decode("utf-8", "replace").strip()
        if not said:  # as when there is no memory for it just now
            raise OSError("the program that reads documents does not start")
        if said != "ready":
            raise Unreadable(said)

    def read(self, path: Path) -> tuple[str, bytes]:
        late = threading.Timer(ANSWER_WITHIN, self.kill)
        late.daemon = True
        late.start()
        try:
            self._in.write(str(path).encode("utf-8", "surrogateescape").hex().encode() + b"\n")
            self._in.flush()
            size, _, how = self._out.readline().decode("ascii").strip().partition(" ")
            said = self._out.read(int(size)) if how else b""
        finally:
            late.cancel()
        if not how or len(said) != int(size):
            raise OSError("the program that reads documents has ended")
        return how, said

    def kill(self) -> None:
        self._proc.kill()

    def close(self) -> None:
        self._proc.kill()
        self._proc.wait()
        for pipe in (self._in, self._out):
            with contextlib.suppress(OSError):
                pipe.close()


def parse_answer(how: str, said: bytes) -> list[Document]:
    """What the program says about a message. It was written by a process that
    had the sender's documents in it: nothing about it is certain."""
    documents = []
    for line in said.split(b"\n", MAX_DOCUMENTS)[:-1]:
        try:
            got: Any = json.loads(line)
            name, state, text, cut = got["name"], got["state"], got["text"], got["cut"]
        except (ValueError, TypeError, KeyError, RecursionError):
            break
        if not (isinstance(name, str) and isinstance(text, str) and state in STATES):
            break
        text = text[:MAX_TEXT] if state == TEXT else ""
        documents.append(Document(name[:1000], state, text, bool(cut)))
    if how != "ok":
        documents.append(Document("", FAILED if how == "died" else TOOLONG))
    return documents


# How reading can end that is not the document's fault, or not for sure.
_ANOTHER_TIME = ("gone", "slow", "killed", "ended")


class AttachmentReader:
    """One thread that reads the documents in the mail of all accounts."""

    def __init__(self) -> None:
        self._change = threading.Condition()
        # Accounts to look at, with whether notmuch has all of their mail, and
        # those to look at again at some time.
        self._waiting: dict[str, tuple[AccountService, bool]] = {}
        self._later: dict[str, tuple[AccountService, bool, float]] = {}
        self._now = ""  # the account whose turn it is
        self._leave = False  # end that turn
        self._ending = False
        self._thread: threading.Thread | None = None
        self._program: _Program | None = None
        self.unreadable = ""  # why no document can be read here

    def look(self, svc: AccountService, whole: bool = False) -> None:
        """An account may have new mail. ``whole``: the last sync has brought
        its index up to date. Returns at once."""
        with self._change:
            if self._ending or svc.documents is None:
                return
            svc.documents.unreadable = self.unreadable
            if self.unreadable:
                return
            svc.documents.looking = True
            svc.documents.mend = lambda: self.look(svc)
            self._later.pop(svc.account.id, None)
            self._waiting[svc.account.id] = svc, whole
            if self._thread is None:
                self._thread = threading.Thread(target=self._loop, name="attachments", daemon=True)
                self._thread.start()
            self._change.notify_all()

    def drop(self, account_id: str, timeout: float = 30) -> None:
        """Have nothing to do with an account any more: its files may go."""
        with self._change:
            self._waiting.pop(account_id, None)
            self._later.pop(account_id, None)
            if self._now == account_id:
                self._end_turn()
            self._change.wait_for(lambda: self._now != account_id, timeout)

    def _end_turn(self) -> None:
        self._leave = True
        if self._program:
            self._program.kill()

    def end(self) -> None:
        """Ask the thread to stop, without waiting; it does not start again."""
        with self._change:
            self._ending = True
            self._waiting.clear()
            self._later.clear()
            self._end_turn()
            self._change.notify_all()

    def stop(self, timeout: float = 10) -> None:
        self.end()
        if self._thread:
            self._thread.join(timeout)

    def _close_program(self) -> None:
        if self._program:
            self._program.close()
            self._program = None

    def _next(self) -> tuple[AccountService, bool] | None:
        """The account whose turn it is, or None at the end."""
        with self._change:
            if not self._waiting:
                self._close_program()
            while not self._waiting and not self._ending:
                now = time.monotonic()
                for account_id, (svc, whole, at) in list(self._later.items()):
                    if at <= now:
                        del self._later[account_id]
                        self._waiting[account_id] = svc, whole
                if not self._waiting:
                    until = min((at - now for _, _, at in self._later.values()), default=None)
                    self._change.wait(until)
            if self._ending:
                self._close_program()
                return None
            self._now = next(iter(self._waiting))
            self._leave = False
            svc, whole = self._waiting.pop(self._now)
            if svc.documents:
                svc.documents.looking = True
            return svc, whole

    def _loop(self) -> None:
        while turn := self._next():
            svc, whole = turn
            index = svc.documents
            assert index is not None  # noqa: S101  (look() sees to that)
            account_id, again, stopped = svc.account.id, False, ""
            try:
                again = self._turn(svc, index, whole)
            except Unreadable as exc:
                log.warning("No search inside attached documents: %s", exc)
                self.unreadable = str(exc)
            except (NoRoom, NotmuchError, sqlite3.Error, OSError) as exc:
                stopped = str(exc)
                if type(exc) is sqlite3.DatabaseError:
                    with contextlib.suppress(OSError, sqlite3.Error):
                        index.begin_anew()  # it is damaged
            except Exception as exc:  # keep the thread alive whatever happens
                log.exception("%s: reading attachments failed", account_id)
                stopped = str(exc) or type(exc).__name__
            if stopped and stopped != index.stopped:  # once, and not every time
                log.warning("%s: reading attachments stopped: %s", account_id, stopped)
            index.stopped = stopped
            with self._change:
                if self._leave:
                    self._close_program()
                if self.unreadable:
                    for other, _ in ((svc, whole), *self._waiting.values()):
                        if other.documents:
                            other.documents.unreadable = self.unreadable
                            other.documents.looking = False
                    self._waiting.clear()
                elif again and not self._leave:
                    self._waiting.setdefault(account_id, (svc, whole))
                elif (stopped or index.left) and not self._leave:
                    self._later[account_id] = svc, whole, time.monotonic() + LATER
                index.looking = account_id in self._waiting
                self._now = ""
                self._change.notify_all()

    def _turn(self, svc: AccountService, index: AttachmentText, whole: bool) -> bool:
        """Look at an account's new mail. True if it is not done, but another
        account is waiting."""
        nm = svc.nm
        if not nm.initialized:
            return False
        index.prepare()
        with index.held():
            todo = index.news(nm)
            while True:
                index.left = len(todo.new) + todo.off
                index.total = max(index.total, index.left)
                done = 0
                while to_do := todo.new or todo.changed:
                    if shutil.disk_usage(index.path.parent).free < ROOM:
                        raise NoRoom("less than 1 GB is free on the disk")
                    self._look_at(to_do[-1], nm, index)
                    if self._leave:
                        return False
                    to_do.pop()
                    done += 1
                    index.left, index.stopped = len(todo.new) + todo.off, ""
                    if done % TURN == 0 and self._waiting:
                        return True
                if index.settle(nm, whole, lambda: self._leave):
                    break
                if self._leave:
                    return False
            if index.total > 100:
                log.info("%s: attachments read: %s", svc.account.id, index.counts())
            index.left = index.total = len(index.to_try_again())
        return False

    def _look_at(self, mid: str, nm: Notmuch, index: AttachmentText) -> None:
        """Read the documents in a message, if that has not been done."""
        files = _by_size(nm.search_files(id_query(mid), check=True), nm.mail_dir)
        sizes = " ".join(map(str, files))
        known = index.known(mid)
        # Without a file it is on its way to another folder, as a rule.
        if known and sizes in ("", known.files) and (known.waits or not known.tries):
            return
        documents: dict[Document, None] = {}
        again = not files  # it is not in its place any more, or not yet
        for path in files.values():
            how, said = self._read(path)
            # Read by its owner meanwhile, it has another name.
            if how == "gone" and not self._leave and (now := current_file(path, nm.mail_dir)):
                how, said = self._read(now)
            if self._leave:
                return
            again = again or how in _ANOTHER_TIME
            if how != "gone":
                documents |= dict.fromkeys(parse_answer(how, said))
        tries = known.tries + 1 if known and known.files == sizes else 1
        if again and tries < TRIES and not any(d.state == TEXT for d in documents):
            index.put_off(mid, sizes, tries)
        else:
            index.add(mid, documents, sizes, tries if again and tries < TRIES else 0)

    def _read(self, path: Path) -> tuple[str, bytes]:
        """What metomail.extract says about a file."""
        for _ in range(2):  # the system may have ended the program
            with self._change:
                if self._leave:
                    return "gone", b""
                program, fresh = self._program, False
                if program is None:
                    program, fresh = _Program(), True
                    self._program = program
            started = not fresh
            try:
                if fresh:
                    program.wait_ready()
                    started = True
                return program.read(path)
            except (Unreadable, OSError, ValueError):
                with self._change:
                    self._close_program()
                if not started and not self._leave:
                    raise
        return "ended", b""
