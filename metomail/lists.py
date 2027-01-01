"""What the server has in a large folder, kept from one sync to the next.

mbsync asks for the UID and flags of every message in a folder, every time. For
445,000 messages Gmail needs two minutes to say so, while it tells in less than
a second which flags have changed since the last time, and in half a second
which messages there are (live, 2027-01-01). Those two answers and the last
list make the next one.

This module has the list and asks for the flags, before mbsync runs. relay.py
then asks which messages there are, in mbsync's own session, and answers mbsync.
Which messages exist is so the server's word every time and never a conclusion:
mbsync removes the local copy of a message that is missing from the list.
"""

from __future__ import annotations

import contextlib
import hashlib
import imaplib
import json
import os
import re
import time
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

# A list that takes this many seconds is worth keeping.
SLOW = 5.0
# After this long the whole list comes from the server again, and is compared.
WHOLE_EVERY = 24 * 3600
# Flags are asked for from the server's state of this many seconds ago on, more
# than once for most. Gmail has been seen to number a change before it shows it
# (reports from other clients; 41 changes in 179 tries of one, 2026-12).
AGAIN = 10 * 60
# What the worker has asked is good for this long. mbsync may first have to
# download the folders before this one.
GOOD_FOR = 15 * 60
# An answer about fewer messages than this should not take so many seconds
# longer than the whole list.
FEW, LONGER = 1000, 5.0

_UID = re.compile(rb"\bUID (\d+)", re.IGNORECASE)
_FLAGS = re.compile(rb"\bFLAGS \(([^()]*)\)", re.IGNORECASE)


class Unable(Exception):
    """The server cannot say what has changed in this folder."""


class NotNow(Exception):
    """It refused to, this time."""


@dataclass
class Known:
    """A folder's messages and their flags."""

    uidvalidity: int
    whole_at: float  # when the server last gave the whole list
    marks: list[tuple[float, int]]  # when it was asked, and its HIGHESTMODSEQ then
    flags: dict[int, str] = field(default_factory=dict)

    def since(self) -> int:
        """The HIGHESTMODSEQ from which on to ask for changes: that of AGAIN
        before the last time, however long ago that was."""
        before = [modseq for at, modseq in self.marks if at <= self.marks[-1][0] - AGAIN]
        return before[-1] if before else self.marks[0][1]

    def asked(self, now: float, modseq: int) -> None:
        old = [mark for mark in self.marks if mark[0] <= now - AGAIN]
        recent = [mark for mark in self.marks if now - AGAIN < mark[0] <= now]
        self.marks = [*old[-1:], *recent, (now, modseq)]


@dataclass
class Order:
    """What the relay is to do when mbsync asks for a folder's list."""

    uidvalidity: int
    modseq: int
    at: float
    whole: bool  # let the server answer, and write it down


# --- on disk ------------------------------------------------------------------


def pack(uids: Iterable[int]) -> str:
    """Ascending numbers as an IMAP set: 1, 2, 3, 7 is "1:3,7"."""
    out: list[str] = []
    first = last = None
    for uid in uids:
        if last is not None and uid == last + 1:
            last = uid
            continue
        if first is not None:
            out.append(str(first) if first == last else f"{first}:{last}")
        first = last = uid
    if first is not None:
        out.append(str(first) if first == last else f"{first}:{last}")
    return ",".join(out)


def unpack(text: str, upto: int = 2**32) -> Iterator[int]:
    """The numbers in an IMAP set, with ``upto`` + 1 for any above ``upto``: a
    server may name ranges without end."""
    for part in text.split(",") if text else ():
        low, _, high = part.partition(":")
        a, b = int(low), int(high or low)
        yield from range(min(a, b, upto + 1), min(max(a, b), upto + 1) + 1)


def clean(flags: str) -> str:
    """Flags in one order. \\Recent is about the session, not the message."""
    return " ".join(sorted(f for f in flags.split() if f.lower() != "\\recent"))


def parse(line: bytes) -> tuple[int, str] | None:
    """UID and flags from a FETCH response; None if it does not have both."""
    uid, flags = _UID.search(line), _FLAGS.search(line)
    return (int(uid[1]), clean(flags[1].decode("ascii", "replace"))) if uid and flags else None


class Book:
    """The file of one folder: its list, and the order for the next mbsync. An
    order from before ``asked`` was for an earlier one, and is none."""

    def __init__(self, directory: Path, server: str, mailbox: str, asked: float = 0.0):
        self.server, self.mailbox = server, mailbox  # server: mbsync.server_id
        self.asked = asked
        self.told = 0  # messages in the last answer to what has changed
        digest = hashlib.sha256(mailbox.encode("utf-8", "surrogateescape")).hexdigest()[:24]
        self.path = directory / f"{digest}.json"
        self.known: Known | None = None
        self.order: Order | None = None

    def load(self) -> Book:
        """Read the file. One that is unreadable, or of another server or
        folder, is as good as none."""
        self.known = self.order = None
        try:
            data = json.loads(self.path.read_text())
            if (data["server"], data["mailbox"]) != (self.server, self.mailbox):
                return self
            known = order = None
            if k := data["known"]:
                flags: dict[int, str] = {}
                for text, uids in k["flags"].items():
                    flags.update(dict.fromkeys(unpack(uids), text))
                marks = [(float(at), int(modseq)) for at, modseq in k["marks"]]
                if len(flags) == k["messages"] and marks:
                    known = Known(
                        int(k["uidvalidity"]),
                        float(k["whole_at"]),
                        marks,
                        dict(sorted(flags.items())),
                    )
            if o := data["order"]:
                order = Order(
                    int(o["uidvalidity"]), int(o["modseq"]), float(o["at"]), bool(o["whole"])
                )
            self.known = known
            self.order = order if order and order.at >= self.asked else None
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass
        return self

    def save(self) -> None:
        known = None
        if k := self.known:
            by_flags: dict[str, list[int]] = {}
            for uid, text in k.flags.items():
                by_flags.setdefault(text, []).append(uid)
            known = {
                "uidvalidity": k.uidvalidity,
                "whole_at": k.whole_at,
                "marks": k.marks,
                "messages": len(k.flags),
                "flags": {text: pack(sorted(uids)) for text, uids in by_flags.items()},
            }
        data = {
            "server": self.server,
            "mailbox": self.mailbox,
            "known": known,
            "order": vars(self.order) if self.order else None,
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(f".{os.getpid()}.tmp")
        try:
            tmp.write_text(json.dumps(data))
            tmp.replace(self.path)
        finally:
            tmp.unlink(missing_ok=True)


# --- asking the server ---------------------------------------------------------


def able(conn: imaplib.IMAP4) -> bool:
    """Whether the server numbers its changes, and says so to this session."""
    offers = {str(c).upper() for c in conn.capabilities}
    if "CONDSTORE" not in offers or any(c.startswith("MESSAGELIMIT=") for c in offers):
        return False  # the latter gives a part of an answer, and says OK to it
    if "ENABLE" in offers:
        with contextlib.suppress(imaplib.IMAP4.error):
            conn.enable("CONDSTORE")
    return True


def _number(conn: imaplib.IMAP4, name: str) -> int:
    _, data = conn.response(name)
    try:
        return int(data[-1] or b"")
    except (TypeError, ValueError, IndexError):
        return 0


def _open(conn: imaplib.IMAP4, mailbox: str) -> tuple[int, int]:
    """Open a folder for reading: its UIDVALIDITY and HIGHESTMODSEQ."""
    quoted = '"' + mailbox.replace("\\", "\\\\").replace('"', '\\"') + '"'
    if "ENABLE" not in {str(c).upper() for c in conn.capabilities}:
        # It asks for them as well, without that command (RFC 7162, 3.1).
        with contextlib.suppress(imaplib.IMAP4.error):
            conn.status(quoted, "(HIGHESTMODSEQ)")
    typ, _ = conn.select(quoted, readonly=True)
    validity, modseq = _number(conn, "UIDVALIDITY"), _number(conn, "HIGHESTMODSEQ")
    if typ != "OK":
        raise NotNow("the server does not open it")
    if not validity or not modseq:
        raise Unable("the server does not number the changes in it")
    return validity, modseq


def _changed(conn: imaplib.IMAP4, since: int) -> dict[int, str]:
    # The modifier goes with the items: Python 3.15's imaplib takes two
    # arguments for UID FETCH and no more.
    try:
        typ, data = conn.uid("FETCH", "1:*", f"(UID FLAGS) (CHANGEDSINCE {since})")
    except imaplib.IMAP4.abort:
        raise
    except imaplib.IMAP4.error as exc:  # BAD
        raise Unable(f"the server does not say what has changed: {exc}") from exc
    if typ != "OK":
        raise NotNow("the server does not say what has changed")
    return dict(found for line in data if isinstance(line, bytes) and (found := parse(line)))


def prepare(conn: imaplib.IMAP4, book: Book) -> str:
    """Bring the flags in a folder's list up to date and leave the order for
    the relay. Returns why the whole list is needed, or "" when it is not."""
    validity, modseq = _open(conn, book.mailbox)
    now, known, why = time.time(), book.known, ""
    if known is None:
        why = "the first time"
    elif known.uidvalidity != validity:
        why = "the folder was made anew"
    elif modseq < known.marks[-1][1]:
        why = "the server's numbers went back"
    if why or known is None:
        book.known = None
    else:
        # Of messages that are gone, or that mbsync will not see yet, too.
        changed = _changed(conn, known.since())
        book.told = len(changed)
        known.flags.update(changed)
        known.asked(now, modseq)
        if not 0 <= now - known.whole_at < WHOLE_EVERY:
            why = "once a day"
    book.order = Order(validity, modseq, now, bool(why))
    book.save()
    return why
