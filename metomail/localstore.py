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
Here all of them are moved: they are what the web UI shows as that one message,
and a backup often holds both deliveries of a list mail. They are deleted
together as well, unless their content differs (devices reuse a Message-ID, and
lists add to the text): the web UI shows one of the two. That one is deleted,
and the other shows up then. notmuch goes on listing what it indexed first,
though, so such messages are indexed anew when their files change
(:func:`show_what_opens`), and a deletion is refused when the list showed the
other one after all (:func:`as_shown`).
"""

from __future__ import annotations

import contextlib
import email
import fcntl
import hashlib
import itertools
import logging
import os
import re
import secrets
import socket
import time
import unicodedata
from collections.abc import Callable, Iterator
from email.message import Message
from pathlib import Path
from typing import IO, Any, Literal, cast

from metomail.imap import Outcome, decode_mutf7, encode_mutf7, message_id_of
from metomail.mime import decode_words
from metomail.notmuch import (
    Notmuch,
    NotmuchError,
    _current_file,
    folder_query,
    id_query,
    read_indexed,
)

log = logging.getLogger("metomail.localstore")

# (Message-ID, folder) → when files were moved there beside others of the same
# message, from which folder, and their names without flags.
Beside = dict[tuple[str, str], tuple[float, str, set[str]]]

# Maildir flags metomail writes, in the ASCII order the Maildir spec asks for.
# T (trashed) is never written: mbsync and other tools expunge such files.
MAILDIR_FLAGS = "DFPRS"
_IMAP_FLAGS = {"\\seen": "S", "\\flagged": "F", "\\answered": "R", "\\draft": "D"}

# What a mailing list puts in a subject, before or after "Re:".
_LIST_NAME = re.compile(r"\[[^\]]*\]")
_HTML_END = re.compile(r"</(?:body|html)\s*>", re.I)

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


def _flags_of(path: Path) -> str:
    return maildir_flags(path.name.partition(":2,")[2])


def _own_name(part: str) -> str:
    """``part`` without modified UTF-7, if that is what it is written in."""
    plain = decode_mutf7(part)
    # A blank of another width or an invisible joiner is part of many names.
    usable = not any(c == "/" or unicodedata.category(c) in ("Cc", "Cs") for c in plain)
    return plain if usable and encode_mutf7(plain) == part else part


class Spelling:
    """Which of an archive's folders a name means that 1.5.0 wrote.

    It gave an archive's folders a mail server's spelling ("M&APw-nih" for
    "Münih"): in queued changes, on disk when mail was moved to one whose name
    is not plain ASCII, and with isync before 1.5 also when they were imported.
    A folder may really be called so ("Foto&Shopping-Liste" can be read as one),
    so a name only stands for another that is known: a folder on disk, or one
    that mail was ``imported`` from."""

    def __init__(self, mail_dir: Path, imported: set[str]):
        self.mail_dir = mail_dir
        # As importer.user_folder names what is in the inbox.
        imported = {re.sub(r"^inbox/", "INBOX/", f, flags=re.I) for f in imported}
        # With the folders above them.
        self.imported = {
            "/".join(f.split("/")[:n]) for f in imported for n in range(1, f.count("/") + 2)
        }

    def own(self, name: str) -> str:
        """The folder's own name; ``name`` when that is no other's spelling."""
        found = plain = name
        # Mail moved to "M&APw-nih" went to "M&-APw-nih": more than once, then.
        while plain not in self.imported:
            last, plain = plain, "/".join(_own_name(p) for p in plain.split("/"))
            if plain == last:
                break
            if self._known(name.split("/"), plain.split("/")):
                found = plain
        return found

    def _known(self, spelled: list[str], plain: list[str]) -> bool:
        """Whether ``plain`` is there, or a folder above it that the two spell
        differently: a name was changed as a whole."""
        tops = ["/".join(plain[:n]) for n in range(1, len(plain) + 1) if plain[:n] != spelled[:n]]
        return any(t in self.imported or (self.mail_dir / t / "cur").is_dir() for t in tops)


def spell_out_names(mail_dir: Path, spelling: Spelling) -> bool:
    """Give an archive's folders their own names, by renames alone: "M&APw-nih"
    becomes "Münih", or its mail goes there. Whether there was any to do, also
    when it could not be done."""
    folders: list[Path] = []
    for path, dirs, _ in os.walk(mail_dir):
        if "cur" in dirs and path != str(mail_dir):
            folders.append(Path(path))
        dirs[:] = [d for d in dirs if d not in ("cur", "new", "tmp") and not d.startswith(".")]
    found = False
    for folder in reversed(folders):  # what is in a folder first
        rel = folder.relative_to(mail_dir).as_posix()
        name = spelling.own(rel)
        if name == rel:
            continue
        found = True
        try:
            _merge(folder, mail_dir, name)
        except OSError as exc:
            # Its mail stays where it is, and can be moved from there; the next
            # sync tries again.
            log.error("Folder %s cannot become %s: %s", rel, name, exc)
            continue
        for left in ("cur", "new", "tmp", "."):
            # Only when empty: whatever else is in there stays.
            with contextlib.suppress(OSError):
                (folder / left).rmdir()
        for above in folder.parents:
            if above == mail_dir:
                break
            with contextlib.suppress(OSError):
                above.rmdir()
        log.info("Folder %s is now %s", rel, name)
    return found


def _merge(source: Path, mail_dir: Path, name: str) -> None:
    """Move a folder's files to the folder ``name``."""
    target = ensure_folder(mail_dir, name)
    for sub in ("cur", "new"):
        for file in list((source / sub).glob("*")):
            there = target / sub / file.name
            if there.exists():
                there = there.with_name(f"{unique_name()}:2,{_flags_of(file)}")
            os.rename(file, there)


class FilesBusy(LocalStoreError):
    """An archive's files are in use, and whoever waited for them gave up."""


@contextlib.contextmanager
def own_files(directory: Path, give_up: Callable[[], bool]) -> Iterator[None]:
    """Keep an archive's files to one of its sync and an import, of this or
    another process: notmuch loses the labels of mail that is moved while it
    indexes, and an import takes mail that is being moved for missing. Raises
    ``FilesBusy`` when ``give_up`` says so while another has them."""
    with (directory / "files.lock").open("ab") as files:
        # An import lets go of the files only for a moment at a time: who waits
        # for them has the turn, and gets them then.
        with (directory / "files.next").open("ab") as turn:
            _wait_for(turn, give_up)
            _wait_for(files, give_up)
        yield


def _wait_for(lock: IO[bytes], give_up: Callable[[], bool]) -> None:
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError as exc:
            if give_up():
                raise FilesBusy("Another process is using this archive's files") from exc
            time.sleep(0.02)
        except OSError:
            return  # a file system without locks, where nothing is imported either


def _stem(path: Path) -> str:
    """A Maildir file's name without its flags, which change."""
    return path.name.partition(":2,")[0]


def _different(
    nm: Notmuch, queries: list[str], into: str | None = None
) -> dict[str, list[tuple[Path, str]]]:
    """The messages found whose files are different mail, with their files and
    these files' contents, the one that opens first. A sync may have moved a
    file ``into`` a folder and not indexed it yet: it is read there, and
    counts as different mail when it is not there either."""
    from metomail.importer import content_of

    found: dict[str, list[tuple[Path, str]]] = {}
    for i in range(0, len(queries), 200):
        query = " or ".join(queries[i : i + 200])
        only = ("--output=messages", "--duplicate=2", "--exclude=false", "--format=json")
        ids = nm.json("search", *only, "--", query, check=True)
        if not ids:
            continue
        query = " or ".join(id_query(m) for m in ids)
        for m in nm.show(query, entire_thread=False, body=False, include_html=False):
            contents = []
            for f in map(Path, m.get("filename") or []):
                raw = read_indexed(f, nm.mail_dir)
                if raw is None and into:
                    raw = read_indexed(nm.mail_dir / into / f.parent.name / f.name, nm.mail_dir)
                if raw is not None or into:
                    contents.append((f, content_of(raw) if raw is not None else ""))
            if len({content for _, content in contents}) > 1:
                found[m["id"]] = contents
    return found


def show_what_opens(nm: Notmuch, queries: list[str]) -> None:
    """Make lists show, of different mail with one Message-ID, the one that opens."""
    try:
        nm.reindex(list(_different(nm, queries)))
    except NotmuchError as exc:
        log.warning("Lists may show other mail than opens: %s", exc)  # as_shown asks


def as_shown(
    nm: Notmuch, message_ids: list[str], folder: str, coming: dict[str, set[str]]
) -> dict[str, str | None]:
    """Of the messages whose files are different mail, the content of the one
    that the web UI shows, to be deleted from ``folder``, where queued changes
    will also take what is in the folders ``coming`` names for a message. None
    when the list showed another one than opens, the one it shows is not in
    there, or a sync is moving them. Of one mail that was delivered twice, by a
    mailing list too, it is the one in there, whichever the list showed."""

    def listed(mid: str) -> list[tuple[Any, ...]]:
        rows = nm.search_threads(id_query(mid), include_excluded=True)
        return [(row.get("subject"), row.get("authors"), row.get("timestamp")) for row in rows]

    shown: dict[str, str | None] = {}
    for mid, files in _different(nm, [id_query(m) for m in message_ids], folder).items():
        if not all(_current_file(f, nm.mail_dir) for f, _ in files):
            shown[mid] = None
            continue
        before = listed(mid)
        nm.reindex([mid])
        opens, first = files[0]
        inside = {nm.mail_dir / name for name in {folder, *coming.get(mid, ())}}
        there = [content for f, content in files if f.parent.parent in inside]
        stale = listed(mid) != before
        if not stale and (first in there or not there):
            shown[mid] = first
            continue
        one = {c for f, c in files if c == first or _one_mail(opens, f, nm.mail_dir)}
        if stale and any(c not in one for _, c in files):
            shown[mid] = None
        elif first in there or not there:
            shown[mid] = first
        else:
            shown[mid] = next((c for c in there if c in one), None)
    return shown


def _one_mail(seen: Path, other: Path, mail_dir: Path) -> bool:
    """Whether two files are deliveries of one mail, so that the other can go
    for the one that was seen: same sender, date and subject, one text has
    every line of the other, as when a mailing list adds its name to the
    subject and a footer to the text, and there is no file in the other that
    was not seen. Sender and date alone do not do: a script can send two mails
    in one second, and a device's clock can stand still."""
    from metomail.importer import header_of

    one, two = (read_indexed(path, mail_dir) or b"" for path in (seen, other))
    for name in (b"from", b"date"):
        if not header_of(one, name) or header_of(one, name) != header_of(two, name):
            return False
    subjects: list[str] = []
    names: list[set[str]] = []
    for raw in (one, two):
        text = header_of(raw, b"subject")[:2000].decode("utf-8", "backslashreplace")
        subject = decode_words(text)
        if "\ufffd" in subject:  # it stands for any letter
            subject = text
        subjects.append("".join(_LIST_NAME.sub("", subject).split()))
        names.append(set(_LIST_NAME.findall(subject)))
    if subjects[0] != subjects[1] or not (names[0] <= names[1] or names[1] <= names[0]):
        return False
    try:
        (x, files), (y, others) = _parts(one), _parts(two)
    except Exception:  # damaged mail: the parser has errors of every kind
        return False
    if files == others and not any(p.strip() for p in x + y):
        return True  # a photo without a word, or nothing but a subject
    return others <= files and any(
        any(p.strip() for p in part) and all(any(p in q for q in whole) for p in part)
        for part, whole in ((x, y), (y, x))
    )


def _parts(raw: bytes) -> tuple[list[str], set[bytes]]:
    """A message's texts, a line break around every line and without the blank
    lines and white space in which deliveries differ, and digests of its files:
    all that is no plain or HTML text, or has a name, and attached mail. Servers
    and backups change transfer encodings and line ends."""
    texts: list[str] = []
    files: set[bytes] = set()
    waiting = [(email.message_from_bytes(raw), False)]
    while waiting:
        part, attached = waiting.pop()
        if part.is_multipart():
            inside = cast(list[Message], part.get_payload())
            if part.get_content_maintype() == "message":
                attached = True
                header = [
                    (name.lower(), "".join(value.split()))
                    for mail in inside
                    for name, value in mail.raw_items()
                    if not name.lower().startswith(("content-", "mime-"))
                ]
                files.add(hashlib.sha256(ascii(header).encode()).digest())
            waiting += [(p, attached) for p in inside]
            continue
        data = cast(bytes, part.get_payload(decode=True) or b"").replace(b"\r\n", b"\n")
        named = part.get_filename() or part.get_content_disposition() == "attachment"
        if attached or named or part.get_content_type() not in ("text/plain", "text/html"):
            files.add(hashlib.sha256(data).digest())
            continue
        try:  # no "replace": different letters must stay different
            text = data.decode(part.get_content_charset() or "utf-8", "backslashreplace")
        except (LookupError, ValueError):
            text = data.decode("latin-1")
        if part.get_content_subtype() == "html":  # a footer comes before its end
            text = _HTML_END.sub("", text).replace("<", "\n<")
        lines = (" ".join(line.split()) for line in text.splitlines())
        texts.append("\n" + "".join(line + "\n" for line in lines if line))
    return texts, files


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
        """The message's files in a folder, the one the web UI shows first."""
        directory = folder_path(self.mail_dir, folder)
        found: dict[Path, None] = {}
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
                found[current] = None
        for path in self._placed.get(message_id, {}).get(folder, set()):
            current = _current_file(path, self.mail_dir)
            if current is not None:
                found[current] = None
        return list(found)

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
        beside: set[str] | None = set() if files and self._files(dest, message_id) else None
        for path in files:
            target = ensure_folder(self.mail_dir, dest) / path.parent.name / path.name
            # An import was killed, and stored it again. Looked for only where
            # the message is: that reads the whole folder.
            if target.exists() or (beside is not None and _current_file(target, self.mail_dir)):
                target = target.with_name(f"{unique_name()}:2,{_flags_of(path)}")
            if beside is not None:
                beside.add(_stem(target))
                self._beside[message_id, dest] = (time.time(), source, beside)
            os.rename(path, target)
            self._placed.get(message_id, {}).get(source, set()).discard(path)
            self._remember(message_id, dest, target)
        return Outcome.DONE if files else Outcome.ABSENT

    def delete(self, sources: list[str], message_id: str, shown: str | None = None) -> str:
        """Delete the message's files, or, of different mail, those that have
        the content that was ``shown``: another time finds nothing then."""
        from metomail.importer import content_of

        source, files = self._locate(sources, message_id)
        if shown or len(files) > 1:
            contents = {path: content_of(path.read_bytes()) for path in files}
            if not shown and len(set(contents.values())) > 1:
                return Outcome.AMBIGUOUS
            files = [path for path in files if contents[path] == (shown or contents[files[0]])]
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
        unless: Literal["message-id", "same"] = "message-id",
    ) -> None:
        """File ``raw`` in ``folder`` unless an earlier attempt already did, as
        ``WriteClient.append``. Imports deliver their files themselves."""
        mid = message_id_of(raw)
        if mid and self._files(folder, mid):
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
