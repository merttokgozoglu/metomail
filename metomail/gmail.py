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

Messages are matched on Message-ID. A message whose labels were read but
that mbsync has not stored holds the cursor so it is read again, for a day
at most.
"""

from __future__ import annotations

import contextlib
import imaplib
import json
import logging
import os
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from metomail.accounts import Account
from metomail.credentials import Credential
from metomail.imap import _quote_mailbox, connect, decode_mutf7
from metomail.mbsync import FIRST_DOWNLOAD, all_mail_synced, first_download, local_folder
from metomail.notmuch import Notmuch, folder_query, id_query, validate_message_id, validate_tag

log = logging.getLogger("metomail.gmail")

FETCH_BATCH = 500
STATE_FILE = ".metomail-gmail-labels.json"
INBOX_CACHE = ".metomail-gmail-inbox.json"
INBOX_LABEL = "\\Inbox"
INBOX_CHECK_EVERY = 24 * 3600
ID_BATCH = 1000
# UIDs per Inbox SEARCH. One answer for a large Inbox (180k messages, measured)
# outgrows imaplib's 1 MB line limit, so the UID space is searched in spans.
INBOX_SEARCH_SPAN = 50_000

_SKIP_PREFIXES = ("\\", "[Gmail]", "[Google Mail]", "CATEGORY_")
_LABELS_RE = re.compile(rb"X-GM-LABELS \(((?:[^()\"]|\"(?:[^\"\\]|\\.)*\")*)\)")
_UID_RE = re.compile(rb"UID (\d+)")
_MODSEQ_RE = re.compile(rb"MODSEQ \((\d+)\)")
_MSGID_RE = re.compile(rb"^Message-ID:[ \t]*(.*(?:\r?\n[ \t].*)*)", re.IGNORECASE | re.MULTILINE)
_SYNTHETIC_ID = "notmuch-sha1-"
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


class LabelSync:
    """Mirror Gmail labels, and the Inbox, as notmuch tags.

    Three passes per run, all metadata only:

    1. Labels of messages new since the last run, by UID range — bounded by
       what mbsync has actually downloaded (its ``MaxPulledUid``), so a long
       first sync is not re-read from the start on every run.
    2. Label changes on older messages, through CONDSTORE (``CHANGEDSINCE``).
    3. Once a day, the whole Inbox: ``SEARCH X-GM-LABELS \\Inbox`` and a diff
       against local ``inbox`` tags. This repairs drift from any cause, and is
       why an imported mailbox comes right on its first run. Message-IDs of
       inbox UIDs are cached, so later checks fetch only new ones.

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
        self.on_progress = on_progress  # batches of new labels read, of how many
        self.state_path: Path = nm.mail_dir / STATE_FILE
        self.cache_path: Path = nm.mail_dir / INBOX_CACHE

    # --- state ------------------------------------------------------------------

    @staticmethod
    def _read(path: Path) -> dict[str, Any]:
        try:
            data: dict[str, Any] = json.loads(path.read_text())
            return data
        except (OSError, json.JSONDecodeError):
            return {}

    @staticmethod
    def _write(path: Path, data: dict[str, Any]) -> None:
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(data))
        tmp.replace(path)

    def max_pulled_uid(self) -> int:
        """Highest All Mail UID mbsync has downloaded, from its sync state."""
        folder = local_folder(self.account, self.account.roles.get("all", ""))
        state = self.nm.mail_dir / folder / ".mbsyncstate"
        top = 0
        try:
            for line in state.read_text(errors="replace").splitlines():
                key, _, value = line.partition(" ")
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
        pulled = self.max_pulled_uid()
        inbox: dict[str, str] | None = None
        conn = connect(self.account.server, self.password)
        try:
            caps = {str(c).upper() for c in conn.capabilities}
            if "CONDSTORE" in caps and "ENABLE" in caps:
                with contextlib.suppress(imaplib.IMAP4.error):
                    conn.enable("CONDSTORE")
            typ, _ = conn.select(_quote_mailbox(all_mail), readonly=True)
            if typ != "OK":
                raise RuntimeError("Cannot open All Mail")
            uidvalidity = _response_int(conn, "UIDVALIDITY")
            uidnext = _response_int(conn, "UIDNEXT")
            highest = _response_int(conn, "HIGHESTMODSEQ")
            if state.get("uidvalidity") != uidvalidity:
                state = {"uidvalidity": uidvalidity, "last_uid": 0, "modseq": 0}
                self.cache_path.unlink(missing_ok=True)

            new: dict[str, tuple[int, set[str], bool]] = {}
            changed: dict[str, tuple[int, set[str], bool]] = {}
            start = int(state.get("last_uid", 0)) + 1
            upper = min((uidnext or 1) - 1, pulled)
            batches = range(start, upper + 1, FETCH_BATCH)
            for n, low in enumerate(batches):
                if len(batches) > 1:
                    self.on_progress(n, len(batches))
                self._fetch(conn, f"{low}:{min(low + FETCH_BATCH - 1, upper)}", None, new)
            if len(batches) > 1:
                self.on_progress(len(batches), len(batches))
            modseq = int(state.get("modseq", 0))
            if modseq and highest and highest > modseq and start > 1:
                self._fetch(conn, f"1:{start - 1}", modseq, changed)

            if time.time() - float(state.get("inbox_checked", 0)) > INBOX_CHECK_EVERY:
                inbox = self._inbox_ids(conn, upper)
        finally:
            with contextlib.suppress(Exception):
                conn.logout()

        if self.busy():
            # Changes made here are still queued: what Gmail just said predates
            # them, and applying it would undo them locally (an archived message
            # back in the inbox) until the next sync. Keep nothing but the id
            # cache; the next run reads the same ranges again.
            if inbox is not None:
                self._write(self.cache_path, inbox)
            log.info("Gmail labels for %s: local changes pending, skipped", self.account.id)
            return {"changed": 0}

        # Gmail's ids -> the ids notmuch stores for them. Messages whose labels
        # changed are old and stored; new ones are checked.
        local_of = {m: [m] for m in self._present([m for m in new if _FUZZY not in m])}
        local_of.update({m: [m] for m in changed if _FUZZY not in m})
        fuzzy = [m for m in {**new, **changed} if _FUZZY in m]
        if fuzzy:
            local_of.update(self._match_fuzzy(fuzzy, self._all_ids()))

        # Labels read for a message mbsync has not stored (a failed download)
        # cannot be applied; stop the cursor before it so it is read again,
        # but not for more than a day, and never for an id that cannot match.
        missing = [u for m, (u, _, _) in new.items() if m not in local_of and _FUZZY not in m]
        last_uid = max(int(state.get("last_uid", 0)), upper)
        held = state.pop("held", None)
        if missing:
            uid = min(missing)
            since = held["since"] if held and held.get("uid") == uid else time.time()
            if time.time() - since <= INBOX_CHECK_EVERY:
                last_uid, state["held"] = uid - 1, {"uid": uid, "since": since}
            else:
                log.warning(
                    "Gmail labels for %s: %d messages never appeared locally; moving on",
                    self.account.id,
                    len(missing),
                )

        known: set[str] = set(state.get("labels", []))
        updates = {m: v for m, v in {**new, **changed}.items() if m in local_of}
        for _, tags, _ in updates.values():
            known |= tags
        self._apply(updates, known, local_of)
        if inbox is not None:
            self._reconcile_inbox(set(inbox.values()))
            self._write(self.cache_path, inbox)
            state["inbox_checked"] = time.time()
        state.update(
            {
                "last_uid": last_uid,
                "modseq": highest or state.get("modseq", 0),
                "labels": sorted(known),
            }
        )
        self._write(self.state_path, state)
        log.info(
            "Gmail labels for %s: %d messages updated in %.1fs",
            self.account.id,
            len(updates),
            time.time() - started,
        )
        return {"changed": len(updates)}

    # --- passes -------------------------------------------------------------------

    def _fetch(
        self,
        conn: imaplib.IMAP4,
        uid_set: str,
        changed_since: int | None,
        out: dict[str, tuple[int, set[str], bool]],
    ) -> None:
        items = "(UID X-GM-LABELS BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])"
        if changed_since:
            # One argument with the modifier: Python 3.15's imaplib takes
            # exactly two for UID FETCH (a third crashed every label pass),
            # and older ones join arguments with spaces, so the wire is the same.
            items += f" (CHANGEDSINCE {changed_since})"
        try:
            typ, data = conn.uid("FETCH", uid_set, items)
        except imaplib.IMAP4.error as exc:
            log.warning("Label FETCH %s failed: %s", uid_set, exc)
            return
        if typ != "OK":
            return
        for item in data:
            if not isinstance(item, tuple) or len(item) < 2:
                continue
            message_id = _message_id(item[1])
            labels = parse_labels(item[0])
            uid = _UID_RE.search(item[0])
            if message_id is None or labels is None or uid is None:
                continue  # unreadable reply: leave this message's tags alone
            tags = {t for t in (label_to_tag(lab) for lab in labels) if t}
            out[message_id] = (int(uid.group(1)), tags, INBOX_LABEL in labels)

    def _inbox_ids(self, conn: imaplib.IMAP4, upper: int) -> dict[str, str] | None:
        """UID -> Message-ID of every message carrying the Inbox label.

        None when any part of the answer is missing: the reconcile removes
        ``inbox`` from whatever is not listed, so a partial list must never
        reach it (an empty list is a valid answer: inbox zero).
        """
        if upper <= 0:
            return None  # mbsync's state is unreadable: nothing to compare against
        uids: list[int] = []
        for low in range(1, upper + 1, INBOX_SEARCH_SPAN):
            span = f"{low}:{min(low + INBOX_SEARCH_SPAN - 1, upper)}"
            try:
                # Quoted: Gmail answers BAD to a bare \Inbox here (measured).
                typ, data = conn.uid("SEARCH", "UID", span, "X-GM-LABELS", '"\\\\Inbox"')
            except imaplib.IMAP4.error as exc:
                log.warning("Inbox SEARCH failed: %s", exc)
                return None
            if typ != "OK" or not data:
                log.warning("Inbox SEARCH failed: %s", typ)
                return None
            uids += [int(x) for x in (data[0] or b"").split()]
        old = self._read(self.cache_path)
        cache = {str(u): old[str(u)] for u in uids if str(u) in old}
        todo = [u for u in uids if str(u) not in cache]
        for i in range(0, len(todo), ID_BATCH):
            uid_set = ",".join(str(u) for u in todo[i : i + ID_BATCH])
            try:
                typ, data = conn.uid(
                    "FETCH", uid_set, "(UID BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])"
                )
            except imaplib.IMAP4.error as exc:
                log.warning("Inbox FETCH failed: %s", exc)
                return None
            if typ != "OK":
                log.warning("Inbox FETCH failed: %s", typ)
                return None
            for item in data:
                if isinstance(item, tuple) and len(item) >= 2:
                    uid = _UID_RE.search(item[0])
                    mid = _message_id(item[1])
                    if uid and mid:
                        cache[uid.group(1).decode()] = mid
        return cache

    def _present(self, message_ids: list[str]) -> set[str]:
        found: set[str] = set()
        for i in range(0, len(message_ids), 200):
            chunk = message_ids[i : i + 200]
            query = " or ".join(id_query(m) for m in chunk)
            found.update(self.nm.search_messages(query, 0, len(chunk) + 10, include_excluded=True))
        return found

    def _all_ids(self) -> set[str]:
        return set(self.nm.search_messages("*", 0, 10**8, include_excluded=True))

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
        updates: dict[str, tuple[int, set[str], bool]],
        known: set[str],
        local_of: dict[str, list[str]],
    ) -> None:
        ops: list[tuple[list[str], list[str], str]] = []
        for message_id, (_, tags, inbox) in updates.items():
            add = sorted(tags | ({"inbox"} if inbox else set()))
            remove = sorted((known - tags) | (set() if inbox else {"inbox"}))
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
        add = sorted(wanted - tagged)
        # A message without a Message-ID gets an id notmuch derives from the
        # file, which Gmail cannot give back: leave those as they are.
        remove = sorted(m for m in tagged - wanted if not m.startswith(_SYNTHETIC_ID))
        ops: list[tuple[list[str], list[str], str]] = [
            (["inbox"], [], id_query(m)) for m in add
        ] + [([], ["inbox"], id_query(m)) for m in remove]
        for i in range(0, len(ops), 5000):
            self.nm.tag_batch(ops[i : i + 5000])
        log.info("Gmail inbox for %s: %d added, %d removed", self.account.id, len(add), len(remove))


def _message_id(header: bytes) -> str | None:
    """The Message-ID as notmuch indexes it: inside <>, else the bare value."""
    m = _MSGID_RE.search(header or b"")
    if not m:
        return None
    value = re.sub(r"\s+", " ", m.group(1).decode("utf-8", errors="replace")).strip()
    inner = re.search(r"<([^>]*)", value)  # an unclosed <id still counts, as in notmuch
    mid = re.sub(r"\s", "", inner.group(1)) if inner else value  # notmuch drops spaces inside <>
    try:
        return validate_message_id(mid) if mid else None
    except ValueError:
        return None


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
