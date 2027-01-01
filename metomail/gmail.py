"""Gmail labels as notmuch tags.

Gmail exposes labels as IMAP folders, but syncing every label folder would
store one copy of a message per label. metomail syncs All Mail once and reads
each message's labels through Gmail's ``X-GM-LABELS`` extension instead, then
mirrors them as tags.

The first run walks All Mail by UID range. Later runs ask only for messages
whose labels changed since the last run (CONDSTORE ``CHANGEDSINCE``), so a
label added or removed in Gmail's own UI shows up here as well.

The Inbox is a label too: ``\\Inbox`` becomes the ``inbox`` tag, and once a
day the whole Inbox is compared with the local tags to repair any drift.
Other system labels (``\\Sent``, ``\\Trash`` …) are skipped: those folders
are synced and provide their tags.

Messages are matched on Message-ID. Those whose labels could not be read, or
whose mail mbsync has not stored yet, are asked for again with the next syncs
(``held`` in the state file). Where the Message-ID does not lead to the message,
its number (the UID) does, through mbsync's state and the file here: Gmail gives
none for a message whose header it cannot read to the end, and notmuch has its
own ids for those that are missing or very long.
"""

from __future__ import annotations

import contextlib
import imaplib
import json
import logging
import math
import os
import re
import time
from collections.abc import Callable, Collection, Iterator, Sequence
from pathlib import Path
from typing import Any, NamedTuple

from metomail.accounts import Account
from metomail.credentials import Credential
from metomail.imap import ImapError, _quote_mailbox, connect, decode_mutf7
from metomail.mbsync import (
    FIRST_DOWNLOAD,
    all_mail_synced,
    first_download,
    local_folder,
    numbers,
)
from metomail.notmuch import (
    RENAMED,
    Notmuch,
    can_name,
    folder_query,
    id_of_file,
    id_query,
    ids_query,
    message_id_in,
    stored_id,
    validate_tag,
)

log = logging.getLogger("metomail.gmail")

FETCH_BATCH = 500
STATE_FILE = ".metomail-gmail-labels.json"
INBOX_CACHE = ".metomail-gmail-inbox.json"
INBOX_LABEL = "\\Inbox"
INBOX_CHECK_EVERY = 24 * 3600
# When that was last done. It was "inbox_checked" up to 1.7.0, which missed some
# messages: under a new name the first check comes with the update, not a day on.
CHECKED = "all_checked"
ID_BATCH = 1000
MAX_REFUSED = 50  # FETCHes in a row; then it is not about single messages
# Connections that may end in a run, and syncs in which a message is asked for
# (about a day). One at which the connection ends counts for LOST of these, and for
# more when that took long: each is another sign-in, or a wait.
MAX_LOST = 20
MAX_TRIES = 300
LOST = 10
SUSPECTS = 20  # asked for together that were only among those a connection ended at
ALONE_FOR = 20  # seconds in a run for those and for the ones asked for alone
MAX_UNLISTED = 5  # runs in a row in which Gmail did not say what has changed
NOBODY = "4294967295"  # the last UID there is: asked for to see that Gmail answers
# UIDs per Inbox SEARCH. One answer for a large Inbox (180k messages, measured)
# outgrows imaplib's 1 MB line limit, so the UID space is searched in spans.
INBOX_SEARCH_SPAN = 50_000

_SKIP_PREFIXES = ("\\", "[Gmail]", "[Google Mail]", "CATEGORY_")
_LABELS_RE = re.compile(rb"X-GM-LABELS \(((?:[^()\"]|\"(?:[^\"\\]|\\.)*\")*)\)")
_UID_RE = re.compile(rb"UID (\d+)")
_NEAR_UID_RE = re.compile(r",U=(\d+)")
_FUZZY = "\ufffd"


def parse_labels(fetch_line: bytes) -> list[str] | None:
    """Labels from one FETCH response line, decoded from modified UTF-7.

    None when the line carries no X-GM-LABELS item at all, which is not the
    same as an empty label list and must not be treated as one.
    """
    m = _LABELS_RE.search(fetch_line)
    if not m:
        return None
    raw = m.group(1)
    labels: list[str] = []
    i, n = 0, len(raw)
    while i < n:
        if raw[i : i + 1] == b" ":
            i += 1
            continue
        if raw[i : i + 1] == b'"':
            j, buf = i + 1, bytearray()
            while j < n and raw[j : j + 1] != b'"':
                if raw[j : j + 1] == b"\\" and j + 1 < n:
                    j += 1
                buf += raw[j : j + 1]
                j += 1
            labels.append(buf.decode("utf-8", errors="replace"))
            i = j + 1
        else:
            j = i
            while j < n and raw[j : j + 1] != b" ":
                j += 1
            labels.append(raw[i:j].decode("utf-8", errors="replace"))
            i = j
    return [decode_mutf7(label) for label in labels]


# Tags metomail derives from folders and flags; a Gmail label with one of
# these names would be mistaken for the folder (a label "spam" hiding mail).
RESERVED = {
    "inbox",
    "unread",
    "sent",
    "draft",
    "flagged",
    "spam",
    "deleted",
    "replied",
    "passed",
    "archive",
    "new",
    "attachment",
    "signed",
    "encrypted",
}


def label_to_tag(label: str) -> str | None:
    label = label.strip()
    if not label or label.startswith(_SKIP_PREFIXES) or label.upper() == "INBOX":
        return None
    if label.lower() in RESERVED:
        return f"{label} (label)"
    try:
        return validate_tag(label)
    except ValueError:
        return None


class Seen(NamedTuple):
    """What Gmail said of one message."""

    uid: int
    id: str | None  # None: only its file can tell
    tags: set[str]
    inbox: bool


class _Cut(Exception):
    """These messages, and those after them, were not read: Gmail refused too much
    (``refused``), the connection ended when these were asked for, and it ended too
    often or there is no other (``lost``), or that was so before (``stopped``)."""

    def __init__(self, uids: Sequence[int], why: str):
        super().__init__(uids, why)
        self.uids = uids
        self.why = why


class LabelSync:
    """Mirror Gmail labels, and the Inbox, as notmuch tags.

    Passes of a run, all metadata only:

    1. Labels of messages new since the last run, by UID range — bounded by
       what mbsync has actually downloaded (its ``MaxPulledUid``), so a long
       first sync is not re-read from the start on every run.
    2. Labels of listed messages (``held``): those that changed since the last
       run, through CONDSTORE (``CHANGEDSINCE``), and those that an earlier run
       has missed.
    3. Once a day, the whole Inbox: ``SEARCH X-GM-LABELS \\Inbox`` and a diff
       against local ``inbox`` tags. This repairs drift from any cause, and is
       why an imported mailbox comes right on its first run. Message-IDs of
       inbox UIDs are cached, so later checks fetch only new ones. It cannot
       tell which messages with an id of notmuch's own left the Inbox, and up to
       1.7.0 the labels of those with a long Message-ID were never applied: the
       labels of all of these are read with it.
    4. Those that Gmail gave no answer for before (``alone``), one at a time, and
       those that were only asked for together with one, in small parts. This
       pass has a time limit: nothing of a run is applied before its end.

    Where Gmail refuses a FETCH or the connection ends, the message it is about
    is looked for at once (see ``_ask``), and the others do not wait for it.

    Gmail's Inbox is a label, not a folder: syncing INBOX as a folder would
    download a second copy of every inbox message (179,240 of them in the
    mailbox that showed this; Gmail allows about 2.5 GB of IMAP downloads a
    day).
    """

    def __init__(
        self,
        account: Account,
        nm: Notmuch,
        password: str | Credential,
        busy: Callable[[], bool] | None = None,
        on_progress: Callable[[int, int], None] = lambda done, total: None,
    ):
        self.account = account
        self.nm = nm
        self.password = password
        # True while local changes wait to reach Gmail (see run()).
        self.busy = busy or (lambda: False)
        self.on_progress = on_progress  # new messages whose labels were read, of how many
        self.state_path: Path = nm.mail_dir / STATE_FILE
        self.cache_path: Path = nm.mail_dir / INBOX_CACHE
        self._conn: imaplib.IMAP4
        self._validity = 0  # All Mail's UIDVALIDITY in this run
        self._refused = 0  # FETCHes in a row
        self._lost = 0  # connections
        self._stopped = False  # Gmail is not asked any more in this run
        # Messages that Gmail gave no answer for, and the tries that this counts for.
        self._left_out: dict[int, int] = {}
        self._suspects: set[int] = set()  # the connection ended at one of these
        self._alone: set[int] = set()  # so in an earlier run, or given no answer then

    # --- state ------------------------------------------------------------------

    @staticmethod
    def _read(path: Path) -> dict[str, Any]:
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _write(path: Path, data: dict[str, Any]) -> None:
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(data))
        tmp.replace(path)

    def max_pulled_uid(self, validity: int = 0) -> int:
        """Highest All Mail UID mbsync has downloaded, from its sync state; 0 if
        that is unknown, or if its numbers are of another ``validity``."""
        top = 0
        try:
            for line in (
                (self._all_mail() / ".mbsyncstate").read_text(errors="replace").splitlines()
            ):
                key, _, value = line.partition(" ")
                if key == "FarUidValidity" and validity and value.strip() != str(validity):
                    log.warning(
                        "Gmail labels for %s: All Mail was made anew on the server; they wait "
                        "until mbsync has gone through it",
                        self.account.id,
                    )
                    return 0
                if key == "MaxPulledUid" and value.strip().isdigit():
                    return int(value)
                first = key.lstrip("+")
                if first.isdigit():
                    top = max(top, int(first))
        except OSError:
            return 0
        return top

    # --- the run ------------------------------------------------------------------

    def run(self) -> dict[str, int]:
        all_mail = self.account.roles.get("all")
        if not all_mail:
            return {"changed": 0}
        started = time.time()
        state = self._read(self.state_path)
        inbox: dict[str, str] | None = None
        try:
            uidvalidity = self._validity = self._open(all_mail)
            conn = self._conn
            uidnext = _response_int(conn, "UIDNEXT")
            highest = _response_int(conn, "HIGHESTMODSEQ")
            if state.get("uidvalidity") != uidvalidity:
                # The tags that came from Gmail are still here.
                labels = state.get("labels", [])
                state = {"uidvalidity": uidvalidity, "last_uid": 0, "modseq": 0, "labels": labels}
                self.cache_path.unlink(missing_ok=True)
            if state.pop("inbox_checked", None) is not None:
                state.pop(CHECKED, None)  # a version up to 1.7.0 has run since
            if CHECKED not in state and any(
                _UID_RE.search(label.encode()) for label in state.get("labels", [])
            ):
                # Up to 1.7.0 such a label could be taken for a message's number.
                self.cache_path.unlink(missing_ok=True)
                state[CHECKED] = 0
            held = {int(u): n for u, n in (state.get("held") or {}).items() if u.isdigit()}
            alone = self._alone = held.keys() & set(state.get("alone", []))

            new: list[Seen] = []
            listed: list[Seen] = []
            start = int(state.get("last_uid", 0))
            upper = min((uidnext or 1) - 1, self.max_pulled_uid(uidvalidity))
            last_uid = self._read_new(start, upper, new)

            modseq = int(state.get("modseq", 0))
            unlisted = 0  # runs in a row that could not ask what changed
            if start and modseq and highest > modseq:
                try:
                    for uid in self._changed(start, modseq):
                        held.setdefault(uid, 0)
                except _Cut as cut:
                    unlisted = int(state.get("unlisted", 0)) + (cut.why != "stopped")
                    if unlisted > MAX_UNLISTED:
                        log.warning("Gmail labels for %s: changes were missed", self.account.id)
                        unlisted = 0
                    else:
                        highest = modseq  # ask again for what has changed since
            answered = self._read_listed(sorted(held.keys() - alone), FETCH_BATCH, listed)

            renamed: set[int] = set()
            # A time still to come is that of a clock that was wrong.
            if not 0 <= time.time() - float(state.get(CHECKED, 0)) <= INBOX_CHECK_EVERY:
                inbox = self._inbox_ids(upper, {s.uid: s.id for s in listed + new if s.id})
                if inbox is not None:
                    renamed = self._renamed() - held.keys() - {s.uid for s in new}
                    held.update(dict.fromkeys(renamed, 0))
                    answered |= self._read_listed(sorted(renamed), FETCH_BATCH, listed)
            # The ones asked for least come first, should it end before all had a turn.
            last = sorted(alone, key=lambda uid: (held[uid], uid))
            until = time.monotonic() + ALONE_FOR
            suspects = [uid for uid in last if not held[uid]]
            answered |= self._read_listed(suspects, SUSPECTS, listed, until)
            answered |= self._read_listed(last[len(suspects) :], 1, listed, until)
        finally:
            with contextlib.suppress(Exception):
                self._conn.logout()

        if self.busy():
            # Changes made here are still queued: what Gmail just said predates
            # them, and applying it would undo them locally (an archived message
            # back in the inbox) until the next sync. Keep nothing but the id
            # cache; the next run reads the same ranges again.
            if inbox is not None:
                self._write(self.cache_path, inbox)
            log.info("Gmail labels for %s: local changes pending, skipped", self.account.id)
            return {"changed": 0}

        read = sorted(new + listed, key=lambda seen: seen.uid)
        # Without an id, the file decides; those without a file here are left out.
        unnamed = {s.uid for s in read if s.id is None}
        ids = self._ids_of(unnamed) if unnamed else {}
        named: dict[str, Seen] = {}
        for s in read:
            m = s.id or ids.get(s.uid)
            if m and (s.uid not in renamed or m.startswith(RENAMED)):
                named[m] = s  # else the header was misread: not this message

        # Gmail's ids -> the ids notmuch stores for them.
        local_of = {m: [m] for m in self._present([m for m in named if _FUZZY not in m])}
        fuzzy = [m for m in named if _FUZZY in m]
        if fuzzy:
            local_of.update(self._match_fuzzy(fuzzy, self._all_ids()))

        # Labels read for a message that mbsync has not stored cannot be applied. An
        # id shows that, but for those that cannot match: there the number does.
        read = [s for s in read if s.uid not in renamed]
        missing = {s.uid for s in read if s.id and s.id not in local_of}
        if doubt := {s.uid for s in read if not s.id or _FUZZY in s.id} - {
            s.uid for m, s in named.items() if m in local_of
        }:
            missing = (missing | doubt) - (doubt & self._uids_here())
        held = self._hold(held, answered, missing)
        alone = (alone - answered) | self._left_out.keys() | self._suspects

        known: set[str] = set(state.get("labels", []))
        updates = {m: s for m, s in named.items() if m in local_of}
        for s in updates.values():
            known |= s.tags
        self._apply(updates, known, local_of)
        if inbox is not None:
            self._reconcile_inbox(set(inbox.values()))
            self._write(self.cache_path, inbox)
            state[CHECKED] = time.time()
        state.update(
            {
                "last_uid": last_uid,
                "modseq": highest or state.get("modseq", 0),
                "labels": sorted(known),
            }
        )
        rare = {
            "unlisted": unlisted,
            "held": held,
            "alone": sorted(alone & held.keys()),
        }
        state = {k: v for k, v in state.items() if k not in rare} | {
            k: v for k, v in rare.items() if v
        }
        self._write(self.state_path, state)
        log.info(
            "Gmail labels for %s: %d messages updated in %.1fs",
            self.account.id,
            len(updates),
            time.time() - started,
        )
        return {"changed": len(updates)}

    # --- passes -------------------------------------------------------------------

    def _open(self, all_mail: str) -> int:
        """Connect to Gmail and open All Mail. Returns its UIDVALIDITY.

        Gmail has answered a FETCH over it then, so that it is about the messages
        asked for when the connection ends, and not an outage."""
        self._conn = conn = connect(self.account.server, self.password)
        caps = {str(c).upper() for c in conn.capabilities}
        if "CONDSTORE" in caps and "ENABLE" in caps:
            with contextlib.suppress(imaplib.IMAP4.error):
                conn.enable("CONDSTORE")
        typ, _ = conn.select(_quote_mailbox(all_mail), readonly=True)
        if typ != "OK":
            raise RuntimeError("Cannot open All Mail")
        try:
            conn.uid("FETCH", NOBODY, "(UID)")
        except imaplib.IMAP4.abort:
            raise
        except imaplib.IMAP4.error:
            pass  # no is an answer, too
        return _response_int(conn, "UIDVALIDITY")

    def _reopen(self, waited: float) -> int:
        """Another connection after one that ended, and what that counts for. Never
        the same one: a late answer would be taken for that to another question."""
        weight = 1 + int(waited // 10)
        self._lost += weight
        self._stopped = True
        with contextlib.suppress(Exception):
            self._conn.shutdown()
        if self._lost <= MAX_LOST:
            try:
                self._stopped = self._open(self.account.roles["all"]) != self._validity
            except (ImapError, imaplib.IMAP4.error, OSError, RuntimeError) as exc:
                log.warning("Gmail labels for %s: no new connection: %s", self.account.id, exc)
                with contextlib.suppress(Exception):
                    self._conn.shutdown()
        return weight * LOST

    def _ask(self, uids: Sequence[int], items: str) -> Iterator[tuple[int, bytes, bytes | None]]:
        """(UID, answer, header) of these messages, lowest first. No header: none was
        asked for, or Gmail told of a change meanwhile.

        Gmail can refuse a whole set for one message in it, or end the connection.
        Then it is asked for in halves, until that message is alone, and is left out.
        A single one is asked for twice: once can be chance.
        """
        todo = [uids]
        again = len(uids) == 1 and uids[0] not in self._alone | self._left_out.keys()
        while todo:
            part = todo.pop()
            if self._stopped:
                raise _Cut(part, "stopped")
            uid_set = (
                f"{part[0]}:{part[-1]}" if isinstance(part, range) else ",".join(map(str, part))
            )
            asked = time.monotonic()
            tries = 1
            try:
                typ, data = self._conn.uid("FETCH", uid_set, items)
            except (imaplib.IMAP4.abort, OSError) as exc:
                log.warning("Gmail FETCH %.60s: no answer: %.200s", uid_set, exc)
                typ, tries = "lost", self._reopen(time.monotonic() - asked)
                if self._stopped:
                    if len(part) == 1:
                        self._left_out[part[0]] = tries
                    raise _Cut(part, "lost") from exc
            except imaplib.IMAP4.error as exc:
                typ, data = "BAD", [exc]
            if typ != "OK":
                if typ != "lost":
                    log.warning("Gmail FETCH %.60s refused: %s %.200s", uid_set, typ, data)
                    self._refused += 1
                    if self._refused > MAX_REFUSED:
                        raise _Cut(part, "refused")
                    self._conn.response("FETCH")  # sent before that: it is asked for again
                if len(part) > 1:
                    half = len(part) // 2
                    todo += [part[half:], part[:half]]
                elif again:
                    again = False
                    todo.append(part)
                else:
                    self._left_out[part[0]] = tries
                continue
            self._refused = 0
            for item in data:
                answer, header = item if isinstance(item, tuple) else (item or b"", None)
                m = _UID_RE.search(_LABELS_RE.sub(b"", answer))  # "UID 1" can be a label
                if m:
                    yield int(m.group(1)), answer, header

    def _fetch(self, uids: Sequence[int], out: list[Seen]) -> None:
        items = "(UID X-GM-LABELS BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])"
        for uid, answer, header in self._ask(uids, items):
            labels = parse_labels(answer)
            if labels is None:
                continue  # unreadable reply: leave this message's tags alone
            tags = {t for t in (label_to_tag(lab) for lab in labels) if t}
            out.append(Seen(uid, _message_id(header), tags, INBOX_LABEL in labels))

    def _read_new(self, read: int, upper: int, out: list[Seen]) -> int:
        """Labels of the messages after ``read``. Returns how far it came."""
        start, self._refused = read, 0
        while read < upper:
            part = range(read + 1, min(read + FETCH_BATCH, upper) + 1)
            try:
                self._fetch(part, out)
            except _Cut as cut:
                if cut.why != "lost":
                    return cut.uids[0] - 1
                self._suspects.update(cut.uids)  # these do not hold up what comes after
                return cut.uids[-1]
            read = part[-1]
            if upper - start > FETCH_BATCH:
                self.on_progress(read - start, upper - start)
        return read

    def _changed(self, upper: int, modseq: int) -> Iterator[int]:
        """The messages up to ``upper`` that changed since. Only their numbers:
        whatever is wrong with one of them, the rest is read."""
        self._refused = 0
        # One argument with the modifier: Python 3.15's imaplib takes exactly two
        # for UID FETCH (a third crashed every label pass), and older ones join
        # arguments with spaces, so the wire is the same.
        for uid, *_ in self._ask(range(1, upper + 1), f"(UID) (CHANGEDSINCE {modseq})"):
            yield uid

    def _read_listed(
        self, uids: list[int], size: int, out: list[Seen], until: float = math.inf
    ) -> set[int]:
        """Labels of these messages, so many at a time. Returns those that need not
        be asked for again on account of Gmail, if they are not left out."""
        self._refused = 0
        answered: set[int] = set()
        try:
            for i in range(0, len(uids), size):
                if time.monotonic() > until:
                    break
                self._fetch(uids[i : i + size], out)
                answered.update(uids[i : i + size])
        except _Cut as cut:
            if cut.why == "lost":
                self._suspects.update(cut.uids)
                # For the second time: from now on, one at a time.
                again = self._alone.intersection(cut.uids)
                self._left_out = dict.fromkeys(again, 1) | self._left_out
        return answered | {s.uid for s in out}

    def _hold(self, held: dict[int, int], answered: set[int], missing: set[int]) -> dict[int, int]:
        """The messages to ask for again, with the number of runs that did."""
        again = dict.fromkeys(missing, 1) | self._left_out
        held = {uid: n for uid, n in held.items() if uid in again or uid not in answered}
        held = dict.fromkeys(self._suspects, 0) | held
        for uid, tries in again.items():
            held[uid] = held.get(uid, 0) + tries
        over = [uid for uid, n in held.items() if n > MAX_TRIES]
        for uid in over:
            del held[uid]
        if over:
            log.warning(
                "Gmail labels for %s: %d messages never came here, or Gmail gave no answer for "
                "them; not asked for again",
                self.account.id,
                len(over),
            )
        return held

    def _inbox_ids(self, upper: int, seen: dict[int, str]) -> dict[str, str] | None:
        """UID -> Message-ID of every message carrying the Inbox label; those of
        the messages in ``seen`` are known.

        None when any part of the answer is missing: the reconcile removes
        ``inbox`` from whatever is not listed, so a partial list must never
        reach it (an empty list is a valid answer: inbox zero).
        """
        if upper <= 0 or self._stopped:
            return None  # mbsync's state is unreadable: nothing to compare against
        self._refused = 0
        uids: list[int] = []
        for low in range(1, upper + 1, INBOX_SEARCH_SPAN):
            span = f"{low}:{min(low + INBOX_SEARCH_SPAN - 1, upper)}"
            try:
                # Quoted: Gmail answers BAD to a bare \Inbox here (measured).
                asked = time.monotonic()
                typ, data = self._conn.uid("SEARCH", "UID", span, "X-GM-LABELS", '"\\\\Inbox"')
            except (imaplib.IMAP4.abort, OSError) as exc:
                log.warning("Inbox SEARCH: no answer: %.200s", exc)
                self._reopen(time.monotonic() - asked)
                return None
            except imaplib.IMAP4.error as exc:
                log.warning("Inbox SEARCH failed: %s", exc)
                return None
            if typ != "OK" or not data:
                log.warning("Inbox SEARCH failed: %s", typ)
                return None
            uids += [int(x) for x in (data[0] or b"").split()]
        # Ids that are not in the index are asked for again: up to 1.7.0 some were
        # misread, and a message can come late.
        old, local = self._read(self.cache_path), self._all_ids()
        cache = {str(u): old[str(u)] for u in uids if old.get(str(u)) in local}
        cache.update({str(u): seen[u] for u in uids if u in seen})
        todo = [u for u in uids if str(u) not in cache]
        rest: list[int] = []
        answered: set[int] = set()
        for i in range(0, len(todo), ID_BATCH):
            try:
                for uid, _, header in self._ask(
                    todo[i : i + ID_BATCH], "(UID BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])"
                ):
                    if header is None:
                        continue
                    answered.add(uid)
                    if mid := _message_id(header):
                        cache[str(uid)] = mid
            except _Cut:
                todo, rest = todo[: i + ID_BATCH], todo[i + ID_BATCH :]
                break
        unnamed = {u for u in todo if str(u) not in cache}
        if unnamed:
            cache.update({str(u): m for u, m in self._ids_of(unnamed).items()})
        if rest:
            self._write(self.cache_path, cache)  # the next run goes on from here
            return None
        if nameless := {u for u in unnamed - answered if str(u) not in cache}:
            here = self._uids_here()
            if not here or nameless & here:
                return None  # one that is here would lose its tag
        return cache

    def _all_mail(self) -> Path:
        return self.nm.mail_dir / local_folder(self.account, self.account.roles.get("all", ""))

    def _ids_of(self, uids: Collection[int]) -> dict[int, str]:
        """The ids notmuch has for messages in All Mail, by UID, from their files."""
        pairs = numbers(self._all_mail(), self._validity)
        uid_of = {near: uid for uid, near in pairs if uid in uids}
        if not uid_of:
            return {}
        found: dict[int, str] = {}
        for sub in ("cur", "new"):
            with contextlib.suppress(OSError), os.scandir(self._all_mail() / sub) as files:
                for file in files:
                    m = _NEAR_UID_RE.search(file.name)
                    uid = uid_of.get(int(m.group(1))) if m else None
                    if uid is not None and (mid := id_of_file(file.path)):
                        found[uid] = mid
        return found

    def _uids_here(self) -> set[int]:
        """UIDs of the messages mbsync has brought; empty if that is not known."""
        return {uid for uid, _ in numbers(self._all_mail(), self._validity)}

    def _renamed(self) -> set[int]:
        """UIDs of the messages in All Mail that notmuch has under ids of its own."""
        here = set()
        for name in self.nm.search_files(f"mid:/^{RENAMED}/"):
            path = Path(name)
            m = _NEAR_UID_RE.search(path.name)
            if m and path.parent.parent == self._all_mail():
                here.add(int(m.group(1)))
        pairs = numbers(self._all_mail(), self._validity)
        return {uid for uid, near in pairs if near in here}

    def _present(self, message_ids: list[str]) -> set[str]:
        found: set[str] = set()
        for i in range(0, len(message_ids), 200):
            chunk = message_ids[i : i + 200]
            query = ids_query(chunk)
            found.update(self.nm.search_messages(query, 0, len(chunk) + 10, include_excluded=True))
        return found

    def _all_ids(self) -> set[str]:
        """All messages that a query can name, so that their tags can be changed."""
        return set(filter(can_name, self.nm.search_messages("*", 0, 10**8, include_excluded=True)))

    @staticmethod
    def _match_fuzzy(gmail_ids: list[str], local: set[str]) -> dict[str, list[str]]:
        """Match ids Gmail mangled (see ``_skeleton``) against local ones."""
        by_skeleton: dict[str, list[str]] = {}
        for m in local:
            if not m.isascii():
                by_skeleton.setdefault(_skeleton(m), []).append(m)
        return {m: sorted(by_skeleton[k]) for m in gmail_ids if (k := _skeleton(m)) in by_skeleton}

    def _apply(
        self,
        updates: dict[str, Seen],
        known: set[str],
        local_of: dict[str, list[str]],
    ) -> None:
        ops: list[tuple[list[str], list[str], str]] = []
        mirrored = first_download(self.nm.mail_dir)
        for message_id, (_, gmail_id, tags, inbox) in updates.items():
            # While INBOX is mirrored beside All Mail, its copy of a message without
            # a Message-ID has an id of its own, and would be there a second time.
            by_folder = mirrored and not gmail_id and message_id.startswith(RENAMED)
            add = sorted(tags | ({"inbox"} if inbox and not by_folder else set()))
            remove = sorted((known - tags) | (set() if inbox or by_folder else {"inbox"}))
            ops += [(add, remove, id_query(m)) for m in local_of[message_id]]
        for i in range(0, len(ops), 5000):
            self.nm.tag_batch(ops[i : i + 5000])

    def _reconcile_inbox(self, wanted: set[str]) -> None:
        """Make local ``inbox`` tags equal Gmail's Inbox label."""
        local = self._all_ids()
        tagged = set(self.nm.search_messages("tag:inbox", 0, 10**8, include_excluded=True))
        if first_download(self.nm.mail_dir):
            # In the INBOX mirror means in Gmail's Inbox, even where All Mail
            # (and so this check's answer) has not reached the message yet.
            tagged -= set(
                self.nm.search_messages(folder_query(INBOX), 0, 10**8, include_excluded=True)
            )
        fuzzy = [m for m in wanted if _FUZZY in m]
        matched = {m for ids in self._match_fuzzy(fuzzy, local).values() for m in ids}
        wanted = (wanted & local) | matched
        add = sorted(
            m
            for m in wanted - tagged
            if not (m.startswith(RENAMED) and first_download(self.nm.mail_dir))  # as in _apply
        )
        # An id of notmuch's own can be missing in Gmail's answer for another
        # reason. Those lose the tag by their labels (see _renamed), not here.
        remove = sorted(m for m in (tagged & local) - wanted if not m.startswith(RENAMED))
        ops: list[tuple[list[str], list[str], str]] = [
            (["inbox"], [], id_query(m)) for m in add
        ] + [([], ["inbox"], id_query(m)) for m in remove]
        for i in range(0, len(ops), 5000):
            self.nm.tag_batch(ops[i : i + 5000])
        log.info("Gmail inbox for %s: %d added, %d removed", self.account.id, len(add), len(remove))


def _message_id(header: bytes | None) -> str | None:
    """The id notmuch has for the message with this header, as Gmail gave it."""
    return _stored(message_id_in(header or b""))


def _stored(gmail_id: str | None) -> str | None:
    """The id notmuch has for one of Gmail's; None when only the file can tell:
    a long id is hashed, and Gmail mangled what would have to be (_skeleton)."""
    if not gmail_id:
        return None
    mid = stored_id(gmail_id)
    return None if mid != gmail_id and _FUZZY in gmail_id else mid


# --- the Inbox during a first download ---------------------------------------------

INBOX = "INBOX"
_SYNC_STATE = (
    ".mbsyncstate",
    ".mbsyncstate.journal",
    ".mbsyncstate.new",
    ".mbsyncstate.lock",
    ".uidvalidity",
    ".isyncuidmap.db",
)


def begin_first_download(account: Account, mail_dir: Path) -> None:
    """Mirror INBOX while a Gmail account's All Mail has never been synced.

    All Mail downloads oldest first; without this a large account would
    show an empty inbox for hours. Accounts that synced before (or were
    imported with their mail) never qualify.
    """
    all_mail = account.roles.get("all")
    if not all_mail or (mail_dir / INBOX).exists():
        return
    if not all_mail_synced(account, mail_dir):
        mail_dir.mkdir(parents=True, exist_ok=True)
        (mail_dir / FIRST_DOWNLOAD).touch()


def retire_inbox_mirror(account: Account, nm: Notmuch, settled: bool) -> bool:
    """Drop the INBOX mirror once All Mail holds every message in it.

    Runs after a sync whose mbsync passes ended with nothing left to pull
    (``settled``). Until All Mail has a copy of every mirrored message, the
    mirror stays and keeps syncing. Returns True if files were removed, so
    the index needs a ``notmuch new``.
    """
    all_mail = account.roles.get("all")
    inbox_dir = nm.mail_dir / INBOX
    if not all_mail or not inbox_dir.is_dir():
        return False
    marker = nm.mail_dir / FIRST_DOWNLOAD
    mirroring = marker.exists()
    if mirroring and not settled:
        return False
    in_inbox = folder_query(INBOX)
    covered = f"{in_inbox} and {folder_query(local_folder(account, all_mail))}"
    total, both = (
        nm.count(in_inbox, include_excluded=True),
        nm.count(covered, include_excluded=True),
    )
    if mirroring and both < total:
        log.info("%s: %d inbox messages not in All Mail yet", account.id, total - both)
        return False
    # Order matters. The INBOX channel goes first (no marker, no channel),
    # then mbsync's state for it, and only then the files: with a channel or
    # state left, mbsync would read the missing files as deletions and send
    # them to Gmail.
    marker.unlink(missing_ok=True)
    for name in _SYNC_STATE:
        (inbox_dir / name).unlink(missing_ok=True)
    prefix = str(inbox_dir) + os.sep
    removed = 0
    for path in nm.search_files(covered):
        if path.startswith(prefix):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(path)
                removed += 1
    left = [f for _, _, files in os.walk(inbox_dir) for f in files]
    if left:
        log.warning(
            "%s: %d files in the old INBOX mirror have no All Mail copy; kept",
            account.id,
            len(left),
        )
    else:
        for sub in ("cur", "new", "tmp"):
            with contextlib.suppress(OSError):
                (inbox_dir / sub).rmdir()
        with contextlib.suppress(OSError):
            inbox_dir.rmdir()
    log.info("%s: INBOX mirror retired, %d duplicate files removed", account.id, removed)
    return removed > 0


def _skeleton(message_id: str) -> str:
    """An id with every non-ASCII character blanked out.

    A Message-ID holding raw 8-bit bytes (``Or\\xfdun``) comes back from
    Gmail with U+FFFD in place of each byte, while notmuch stores each byte
    decoded as Latin-1 (``Orýun``); measured 2026-12-07. Both keep one
    character per byte, so the two compare equal on this skeleton.
    """
    return re.sub(r"[^\x00-\x7f]", "?", message_id)


def _response_int(conn: imaplib.IMAP4, name: str) -> int:
    _typ, data = conn.response(name)
    try:
        return int(data[0]) if data and data[0] else 0
    except (TypeError, ValueError):
        return 0
