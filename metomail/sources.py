"""Reading a source of mail to import: which folders it has, and which files.

``scan`` walks everything below the source once (``_survey``), then names the
folders it found. The mailbox may sit at any depth: what is above it
(``var/vmail/example.com/alice/Maildir``) is left out of the names. Two rules
hold everywhere:

* **Nothing is passed over in silence.** The source may be the only copy of
  its mail, about to be deleted because the import said "done". What cannot or
  will not be read is counted and named (``Source.notes``).
* **Nobody's mail is mixed.** A source with several mailboxes keeps each under
  its own name, none of it in the account's Inbox or Sent.

Everything in a source is hostile: names are cleaned before they become
folders (``clean_part``) and made fit to print (``shown``), and symbolic links
are never followed.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import stat
import unicodedata
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from metomail.imap import NAME_HINTS, decode_mutf7, encode_mutf7
from metomail.localstore import maildir_flags

log = logging.getLogger("metomail.sources")

Kind = Literal["tuta", "maildir"]
KINDS: tuple[Kind, ...] = ("tuta", "maildir")

MAX_DEPTH = 12  # folders nested deeper are not read
MAX_PART = 120  # characters of one folder name
MAX_ENCODED = 200  # and bytes of it on disk and on the server; file systems allow 255
MAX_NAMED = 5  # names given in a note; the rest are counted

# Folder names that mean a role, beyond those servers are searched for
# (imap.NAME_HINTS): the languages Tuta's apps and common servers use.
_MORE_NAMES: dict[str, tuple[str, ...]] = {
    "inbox": (
        "inbox",
        "gelen kutusu",
        "posteingang",
        "boîte de réception",
        "bandeja de entrada",
        "caixa de entrada",
        "postvak in",
        "posta in arrivo",
        "входящие",
        "вхідні",
        "odebrane",
        "indbakke",
        "inkorgen",
        "innboks",
        "saapuneet",
        "doručená pošta",
        "beérkezett üzenetek",
        "收件箱",
        "受信トレイ",
        "εισερχόμενα",
    ),
    "sent": (
        "skickat",
        "sendt",
        "lähetetyt",
        "itens enviados",
        "odeslaná pošta",
        "elküldött üzenetek",
        "надіслані",
        "已发送",
        "送信済み",
        "απεσταλμένα",
    ),
    "drafts": (
        "utkast",
        "kladder",
        "luonnokset",
        "rascunhos",
        "koncepty",
        "piszkozatok",
        "чернетки",
        "草稿",
        "下書き",
        "πρόχειρα",
    ),
    "trash": (
        "papperskorgen",
        "papperskorg",
        "papirkurv",
        "papirkurven",
        "roskakori",
        "lixeira",
        "koš",
        "kuka",
        "кошик",
        "已删除",
        "ゴミ箱",
        "κάδος",
    ),
    "spam": ("skräppost", "søppelpost", "roskaposti", "lixo eletrônico", "nevyžádaná pošta"),
    "archive": ("arkiv", "arkisto", "arquivo", "all mail", "alle nachrichten", "tüm postalar"),
}
HINTS: dict[str, tuple[str, ...]] = {
    role: NAME_HINTS.get(role, ()) + names for role, names in _MORE_NAMES.items()
}

_TUTA_EXPORT = re.compile(r"^TutaExport[-_ ]", re.I)
TUTA_NAME = re.compile(r"^(\d{4})-(\d{2})-(\d{2})-(\d{2})h(\d{2})m(\d{2})s")
# How the name of a Maildir file begins (qmail's and Dovecot's "<time>.",
# offlineimap's "<time>_"), and the flags it ends in; ";", "!" and "_" where a
# ":" cannot be in a file name.
_DELIVERED = re.compile(r"^\d{9,}[._]")
_FLAGS = re.compile(r"[:;!_]2,([A-Za-z]*)$")
_UNSAFE = re.compile(r'[\x00-\x1f\x7f/\\"\ud800-\udfff]')
_SURROGATE = re.compile(r"[\ud800-\udfff]")
_UNPRINTABLE = re.compile(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")

_MAILDIR_NAMES = ("maildir", ".maildir")
# Folders that only the top of a mailbox has: they tell where it begins.
_TELLING = ("sent", "drafts", "trash", "spam")
# What servers put above every other folder.
_ABOVE_ALL = re.compile(r"^(INBOX|\[(gmail|google ?mail)\])$", re.I)
_DOTTED = re.compile(r"^(INBOX|\[(?:Gmail|Google ?Mail)\])\.(.+)$", re.I)
# Hidden directories that hold no mail, unless they are Maildir folders called
# so (".Git" is the folder "Git"); and those with copies, or with what was
# thrown away, which are named in the notes.
_NEVER_MAIL = re.compile(
    r"^(\.(notmuch|spotlight-.*|fseventsd)|@eadir|courierimap(keywords|hieracl))$", re.I
)
_COPIES = re.compile(r"^\.(snapshots?|zfs|cache|trash|trashes|trash-.*)$", re.I)
# Files that mail servers and clients keep beside the mail, and desktops
# anywhere: not worth a note.
_INDEXES = re.compile(
    r"^(\._.*|\.DS_Store|Thumbs\.db|desktop\.ini|subscriptions|maildirsize|maildirfolder"
    r"|dovecot[.-].*|courier(imap|pop3).*|\.(mbsyncstate.*|uidvalidity|isyncuidmap\.db|metomail.*)"
    r"|.*\.(msf|cmeta|ibex\.index.*|ev-summary.*))$",
    re.I,
)


class ImportError_(ValueError):
    """A source that cannot be imported (named so as not to shadow ImportError)."""


# --- names ------------------------------------------------------------------------


def shown(name: str) -> str:
    """A file or folder name fit for a report, a response or a terminal: bytes
    that are not UTF-8 (a Windows zip unpacked on Linux), control and
    direction-changing characters become replacement characters."""
    text = name.encode("utf-8", "surrogateescape").decode("utf-8", "replace")
    return _UNPRINTABLE.sub("\ufffd", text)


def _short_digest(name: str) -> str:
    return hashlib.sha256(name.encode("utf-8", "surrogateescape")).hexdigest()[:6]


def _size(name: str) -> int:
    """Bytes a folder name takes: on the server (modified UTF-7) or on disk."""
    return max(len(encode_mutf7(name)), len(name.encode()))


def clean_part(name: str) -> str:
    """A folder name safe to become a folder: no separators, quotes, control
    characters, leading dots or names Maildir reserves."""
    whole = name
    name = _UNSAFE.sub("_", unicodedata.normalize("NFC", name)).strip()
    name = name.lstrip(".").strip()
    if not name or name.lower() in ("cur", "new", "tmp"):
        name = f"_{name}"
    # Modified UTF-7 makes three bytes and more of one accented letter. A name
    # that is cut ends in a digest of all of it, so two long names that begin
    # alike stay two folders.
    # So do names that differ only in bytes that are no text.
    if len(name) > MAX_PART or _size(name) > MAX_ENCODED or _SURROGATE.search(whole):
        tail = "~" + _short_digest(whole)
        name = name[:MAX_PART]
        while _size(name + tail) > MAX_ENCODED:
            name = name[:-1]
        name = name.rstrip() + tail
    return name


def _normal(name: str) -> str:
    # casefold() turns Turkish "İ" into "i" plus a combining dot: "İstenmeyen".
    return unicodedata.normalize("NFC", name).strip().casefold().replace("\u0307", "")


def role_for(name: str) -> str | None:
    """The role a folder name stands for ("Gönderilenler" → sent), or None."""
    key = _normal(name)
    return next((role for role, hints in HINTS.items() if key in hints), None)


# --- what a source holds ------------------------------------------------------------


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
class Left:
    """What a source has that will not be imported."""

    unreadable: list[str] = field(default_factory=list)  # directories, as paths below it
    copies: list[str] = field(default_factory=list)  # snapshots and wastebaskets
    deep: int = 0  # directories nested too deep
    links: int = 0
    eml: int = 0  # .eml files beside Maildir folders
    other: int = 0  # files that are neither

    def notes(self) -> list[str]:
        def named(paths: list[str]) -> str:
            more = len(paths) - MAX_NAMED
            return ", ".join(paths[:MAX_NAMED]) + (f" and {more} more" if more > 0 else "")

        return [
            text
            for there, text in (
                (
                    self.unreadable,
                    f"NOT READ, no permission or a disk error: {named(self.unreadable)}",
                ),
                (self.deep, f"Not read, nested more than {MAX_DEPTH} deep: {self.deep} folders"),
                (
                    self.eml,
                    f"Not read, .eml files beside a Maildir: {self.eml} "
                    "(import their folder on its own)",
                ),
                (self.other, f"Not read, neither .eml nor a Maildir's mail: {self.other} files"),
                (self.copies, f"Not looked into: {named(self.copies)}"),
                (self.links, f"Not followed: {self.links} symbolic links"),
            )
            if there
        ]


@dataclass
class Source:
    kind: Kind
    root: Path  # the source as given
    folders: list[SourceFolder]
    inside: str = ""  # where below it the mailbox was found; "" for the source itself
    left: Left = field(default_factory=Left)

    @property
    def messages(self) -> int:
        return sum(len(f.files) for f in self.folders)

    @property
    def complete(self) -> bool:
        """Whether every file in it is accounted for. Not when anything is left
        out, whatever it is: that decides whether the source may be deleted."""
        return not self.left.notes()

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "messages": self.messages,
            "inside": self.inside,
            "folders": [f.to_dict() for f in self.folders],
            "notes": self.left.notes(),
            "complete": self.complete,
        }


# --- walking it ------------------------------------------------------------------


Rel = tuple[str, ...]


@dataclass
class _Box:
    """A directory with mail in it, anywhere below a source."""

    rel: Rel  # its path below the source, as on disk
    dotted: tuple[bool, ...]  # which parts of it are Maildir++ folders (".Work.2024")
    mail: list[tuple[Path, str]] | None  # a Maildir's files and flags; None for no Maildir
    eml: list[Path]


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


class _Survey:
    """Every directory below ``root`` that has mail in it."""

    def __init__(self, root: Path, kind: Kind | None):
        self.kind = kind
        self.boxes: list[_Box] = []
        self.left = Left()
        self._walk(root, (), (), 0)

    def _entries(self, path: Path, rel: Rel) -> list[os.DirEntry[str]]:
        try:
            with os.scandir(path) as it:
                return sorted(it, key=lambda e: e.name)
        except OSError as exc:
            log.warning("Cannot read %s: %s", shown(str(path)), exc.strerror)
            self.left.unreadable.append(shown("/".join(rel)) or "the source itself")
            return []

    def _walk(self, path: Path, rel: Rel, dotted: tuple[bool, ...], depth: int) -> None:
        dirs: dict[str, os.DirEntry[str]] = {}
        eml: list[Path] = []
        other = 0
        for e in self._entries(path, rel):
            if e.is_symlink():
                self.left.links += 1
            elif _is_dir(e):
                dirs[e.name] = e
            elif _INDEXES.match(e.name):
                continue
            elif e.name.lower().endswith(".eml") and _is_file(e):
                eml.append(Path(e.path))
            else:
                other += 1
        mail = self._maildir(rel, dirs)
        hidden = bool(rel) and rel[-1].startswith(".")
        if mail is None and rel and _NEVER_MAIL.match(rel[-1]):
            return
        if mail is None and hidden and _COPIES.match(rel[-1]):
            self.left.copies.append(shown("/".join(rel)))
            return
        if rel:
            named = rel[-1].lower() in _MAILDIR_NAMES
            dotted = (*dotted, hidden and mail is not None and not named)
        if mail is not None or eml:
            self.boxes.append(_Box(rel, dotted, mail, eml))
        self.left.other += other
        below = [n for n in dirs if mail is None or n not in ("cur", "new", "tmp")]
        if depth >= MAX_DEPTH:
            self.left.deep += len(below)
            return
        for name in below:
            self._walk(Path(dirs[name].path), (*rel, name), dotted, depth + 1)

    def _files(self, path: Path, rel: Rel) -> list[os.DirEntry[str]]:
        """The files of ``cur`` or ``new``, with those in directories in there:
        ``cp -r cur`` run twice makes ``cur/cur``."""
        out: list[os.DirEntry[str]] = []
        for e in self._entries(path, rel):
            if e.is_symlink():
                self.left.links += 1
            elif _is_dir(e):
                if len(rel) > 2 * MAX_DEPTH:
                    self.left.deep += 1
                else:
                    out += self._files(Path(e.path), (*rel, e.name))
            elif not _INDEXES.match(e.name):
                out.append(e)
        return out

    def _maildir(
        self, rel: Rel, dirs: dict[str, os.DirEntry[str]]
    ) -> list[tuple[Path, str]] | None:
        """The mail of a Maildir with these subdirectories, or None for a
        directory that is no Maildir.

        Archivers may drop empty directories, so one of ``cur`` and ``new``
        will do when its files are named as in a Maildir. A Tuta export may
        have folders called "new" and "tmp"."""
        subs = [n for n in ("new", "cur") if n in dirs]
        if self.kind == "tuta" or not subs or any(_TUTA_EXPORT.match(p) for p in rel):
            return None
        before = Left(**{**vars(self.left), "unreadable": list(self.left.unreadable)})
        out: list[tuple[Path, str]] = []
        delivered = exported = 0
        for sub in subs:
            for e in self._files(Path(dirs[sub].path), (*rel, sub)):
                m = _FLAGS.search(e.name)
                flags = maildir_flags(m[1]) if m else ""
                exported += bool(TUTA_NAME.match(e.name))
                delivered += bool(m) or bool(_DELIVERED.match(e.name))
                # Mail in new/ is unread, whatever else its name says of it.
                out.append((Path(e.path), flags.replace("S", "") if sub == "new" else flags))
        closed = len(self.left.unreadable) > len(before.unreadable)
        if delivered or closed or (not exported and (len(subs) == 2 or "tmp" in dirs)):
            if "tmp" in dirs:  # deliveries that were never finished
                self.left.other += len(self._files(Path(dirs["tmp"].path), (*rel, "tmp")))
            return out
        # No Maildir: its cur or new is walked like any folder, and counted then.
        self.left = before
        return None


def _common(paths: Iterable[Rel]) -> Rel:
    """The path all of ``paths`` begin with."""
    shared: list[str] = []
    for names in zip(*paths, strict=False):
        if len(set(names)) > 1:
            break
        shared.append(names[0])
    return tuple(shared)


# --- naming its folders ------------------------------------------------------------


Folders = dict[tuple[str, ...], SourceFolder]


def _folder(folders: Folders, names: tuple[str, ...], roles: bool = True) -> SourceFolder:
    """The source folder for a path of names; with ``roles``, a well-known name
    at the top stands for its role."""
    if len(names) > MAX_DEPTH:  # ".a.b.c…" is deep without a directory
        names = (*names[: MAX_DEPTH - 1], ".".join(names[MAX_DEPTH - 1 :]))
    cleaned = tuple(clean_part(n) for n in names)
    if not roles and cleaned and cleaned[0].upper() == "INBOX":
        # The mailbox of a user called "inbox": not this account's inbox.
        cleaned = (f"{cleaned[0]}_", *cleaned[1:])
    role = None
    if roles:
        role = role_for(cleaned[0]) if len(cleaned) == 1 else "inbox" if not cleaned else None
    key = (role,) if role else ("", *cleaned)
    if key not in folders:
        label = shown("/".join(names)) or "(top level)"
        folders[key] = SourceFolder(label=label, role=role, parts=cleaned)
    return folders[key]


def _read_tuta(boxes: list[_Box], folders: Folders, source: str) -> Rel:
    """Folders of ``.eml`` files, named below the ``TutaExport-<date>`` they
    are in, else below what they all share. Returns where that is."""

    def export(rel: Rel) -> int:
        """How many parts of a path lead to and name its TutaExport."""
        first = next((i for i, n in enumerate(rel) if _TUTA_EXPORT.match(n)), None)
        if first is None:
            return 0
        while first + 1 < len(rel) and _TUTA_EXPORT.match(rel[first + 1]):
            first += 1
        return first + 1

    # Exports side by side read as one: they overlap, and what they share is
    # imported once. Exports in different directories may be of two people, as
    # may an export and another tree.
    parents = {b.rel[: export(b.rel) - 1] for b in boxes if export(b.rel)}
    plain = [b.rel[:-1] for b in boxes if not export(b.rel)]
    top = _common([*parents, *plain])
    several = len(parents) + bool(plain) > 1
    exports = set()
    for b in boxes:
        cut = export(b.rel)
        exports.add(b.rel[:cut])
        above: Rel = ()
        if several and cut:
            above = b.rel[len(top) : cut - 1] or (source,)
        names = (*above, *b.rel[cut or len(top) :])
        folder = _folder(folders, names, roles=not several)
        # The export says nothing of read state: all of it was read in Tuta.
        flags = "DS" if folder.role == "drafts" else "S"
        folder.files.extend((path, flags) for path in b.eml)
    return next(iter(exports)) if len(exports) == 1 and not plain else top


def _maildir_names(rel: Rel, dotted: tuple[bool, ...]) -> tuple[str, ...]:
    """What a path on disk is called in the mailbox: "Work", ".Projects.2024"
    → Work/Projects/2024."""
    names: list[str] = []
    for part, is_folder in zip(rel, dotted, strict=True):
        if is_folder:
            # Maildir++: ".Work.Projects" is Work/Projects; Courier also puts
            # an "INBOX." in front of every folder.
            inner = [decode_mutf7(p) for p in part[1:].split(".") if p]
            names += inner[1:] if len(inner) > 1 and inner[0].upper() == "INBOX" else inner
            continue
        m = re.match(r"^\.(.+)\.directory$", part)  # KMail: the folders in one called so
        name = m[1] if m else part.lstrip(".") or part
        names.append(decode_mutf7(name.removesuffix(".sbd")))  # and Thunderbird
    return tuple(names)


def _plain_names(names: tuple[str, ...]) -> tuple[str, ...]:
    """Folder names without what a server puts above every folder: INBOX, or
    Gmail's [Gmail]; also as one name, as offlineimap writes them."""
    if len(names) == 1 and (m := _DOTTED.match(names[0])):
        names = (m[1], *(m[2].split(".") if m[1].upper() == "INBOX" else (m[2],)))
    if len(names) > 1 and _ABOVE_ALL.match(names[0]):
        names = names[1:]
    return names


def _part_name(part: str) -> str:
    """What one directory is called in the mailbox: "[Gmail].sbd" → [Gmail]."""
    return "/".join(_maildir_names((part,), (False,)))


def _mailboxes(boxes: list[_Box]) -> set[Rel]:
    """The directories that are the top of a mailbox, rather than a folder."""
    named: set[Rel] = set()  # called Maildir, or the source itself
    telling: list[_Box] = []  # "Sent", "Trash": what they are in is a mailbox
    for b in boxes:
        named |= {b.rel[: i + 1] for i, p in enumerate(b.rel) if p.lower() in _MAILDIR_NAMES}
        if not b.rel or (len(b.rel) == 1 and b.dotted[0]):
            named.add(())
        if b.rel:
            names = _plain_names(_maildir_names(b.rel[-1:], b.dotted[-1:]))
            if len(names) == 1 and role_for(names[0]) in _TELLING:
                telling.append(b)
    dotted = {b.rel[:-1] for b in telling if b.dotted[-1]}  # Maildir++: ".Sent"
    plain: set[Rel] = set()  # folders in folders: "Sent"
    for b in telling:
        # The mailbox of a user called "spam" tells nothing.
        if not b.dotted[-1] and b.rel not in dotted:
            top = b.rel[:-1]
            while top and _ABOVE_ALL.match(_part_name(top[-1])):
                top = top[:-1]
            plain.add(top)

    def below(rel: Rel, tops: set[Rel]) -> bool:
        return any(rel[:n] in tops for n in range(len(rel)))

    # Nor does it when its neighbours are mailboxes themselves: a domain with
    # the users alice, bob and spam. An inbox beside them says it is a folder.
    users = {r[:-1] for r in dotted | named if r}
    # Also with folders in folders, when it is more than one ("Work/Sent"), and
    # the top has not a Sent and a Trash of its own.
    neighbours = Counter(r[:-1] for r in plain if r)
    roles: dict[Rel, set[str | None]] = {}
    for b in telling:
        if not b.dotted[-1] and b.rel not in plain:
            roles.setdefault(b.rel[:-1], set()).add(role_for(_part_name(b.rel[-1])))
    users |= {r for r, n in neighbours.items() if n > 1 and len(roles.get(r, ())) < 2}
    inboxes = {
        b.rel[:-1]
        for b in boxes
        if b.rel and b.rel not in dotted and _part_name(b.rel[-1]) in ("INBOX", "Inbox")
    }
    own = {b.rel for b in boxes}
    plain = {r for r in plain if r not in users or r in own or r in inboxes}
    # A folder may have a "Sent" of its own; it is no mailbox for that.
    dotted = {r for r in dotted if not below(r, plain)}
    return named | dotted | {r for r in plain if not below(r, named | dotted | plain)}


def _read_maildir(boxes: list[_Box], folders: Folders, source: str) -> Rel:
    """The folders of the mailbox in ``boxes``; with several mailboxes (a
    server's ``vmail`` directory), each under its own name. Returns the path
    above the names used."""
    tops = _mailboxes(boxes)

    def top_of(rel: Rel) -> Rel | None:
        return next((rel[:n] for n in range(len(rel), -1, -1) if rel[:n] in tops), None)

    # Mailboxes without a message (an unused mail program's) are none, but an
    # empty INBOX still shows where the names of the other folders begin.
    full = [b for b in boxes if b.mail]
    used = {t for b in full if (t := top_of(b.rel)) is not None}
    alone = [b.rel for b in full if top_of(b.rel) is None]  # folders in no such mailbox

    def add(box: _Box, above: tuple[str, ...], start: int, roles: bool) -> None:
        names = _maildir_names(box.rel[start:], box.dotted[start:])
        folder = _folder(folders, (*above, *(_plain_names(names) if roles else names)), roles)
        folder.files.extend(box.mail or [])

    if len(used) + bool(alone) <= 1:  # one mailbox, or the folders of one
        empty = [b.rel for b in boxes if b.rel and role_for(_part_name(b.rel[-1])) == "inbox"]
        inside = next(iter(used)) if used else _common(r[:-1] for r in [*alone, *empty])
        for box in full:
            add(box, (), len(inside), roles=True)
        return inside

    # alice/Maildir is alice's, unless she has more there ("Maildir.old").
    beside = Counter(rel[:n] for rel in (*used, *alone) for n in range(len(rel) + 1))

    def person(top: Rel) -> Rel:
        short = top[:-1] if top and top[-1].lower() in _MAILDIR_NAMES else top
        return top if beside[short] > 1 else short

    persons = {top: person(top) for top in used}
    inside = _common([*persons.values(), *(rel[:-1] for rel in alone)])
    for box in full:
        top = top_of(box.rel)
        if top is None:
            add(box, (), len(inside), roles=False)
        else:
            above = persons[top][len(inside) :] or (top[-1] if top else source,)
            add(box, _maildir_names(above, (False,) * len(above)), len(top), roles=False)
    return inside


def detect(root: Path) -> Kind | None:
    """What kind of source ``root`` is, or None."""
    return _kind(_Survey(root, None).boxes)


def _kind(boxes: list[_Box]) -> Kind | None:
    if any(b.mail for b in boxes):
        return "maildir"
    if any(b.eml for b in boxes):
        return "tuta"
    return "maildir" if boxes else None


def scan(root: Path, kind: Kind | None = None) -> Source:
    """Read a source's folders and file names (not yet the files)."""
    try:
        if not stat.S_ISDIR(os.lstat(root).st_mode):
            raise ImportError_("The source is not a folder")
    except OSError as exc:
        raise ImportError_(f"The source cannot be read: {exc.strerror}") from exc
    if kind is not None and kind not in KINDS:
        raise ImportError_(f"Unknown kind of source: {kind}")
    survey = _Survey(root, kind)
    boxes, left = survey.boxes, survey.left
    found = kind or _kind(boxes)
    if found is None:
        raise ImportError_("; ".join(["No .eml files or Maildir folders found", *left.notes()]))
    folders: Folders = {}
    name = root.name or "mail"
    if found == "tuta":
        inside = _read_tuta([b for b in boxes if b.eml], folders, name)
    else:
        left.eml = sum(len(b.eml) for b in boxes)
        inside = _read_maildir([b for b in boxes if b.mail is not None], folders, name)
    return Source(
        kind=found,
        root=root,
        folders=[f for f in folders.values() if f.files],
        inside=shown("/".join(inside)),
        left=left,
    )


# --- the import folder --------------------------------------------------------------


def _sources_in(directory: Path) -> dict[str, Path]:
    """The folders directly in the import directory, by the name they are
    listed under: one of its own for each, also where ``shown`` makes two of
    them look the same."""
    try:
        with os.scandir(directory) as it:
            entries = sorted(it, key=lambda e: e.name)
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise ImportError_(f"The import folder cannot be read: {exc.strerror}") from exc
    out: dict[str, Path] = {}
    for e in entries:
        if not e.name.startswith(".") and _is_dir(e):
            name = shown(e.name)
            out[name if name == e.name else f"{name} ({_short_digest(e.name)})"] = Path(e.path)
    return out


def list_sources(directory: Path) -> list[dict[str, Any]]:
    """The sources waiting in the import directory, for the web UI."""
    out: list[dict[str, Any]] = []
    for name, path in _sources_in(directory).items():
        try:
            out.append({"name": name, **scan(path).to_dict()})
        except ImportError_ as exc:
            out.append(
                {"name": name, "kind": None, "messages": 0, "folders": [], "error": str(exc)}
            )
    return out


def resolve_source(directory: Path, name: str) -> Path:
    """A source the web UI may import, by the name ``list_sources`` gives it: a
    folder directly in the import directory, never a link or a path."""
    path = _sources_in(directory).get(name)
    if path is None:
        raise ImportError_("Not a source in the import folder")
    return path
