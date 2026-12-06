"""Gmail labels as notmuch tags.

Gmail exposes labels as IMAP folders, but syncing every label folder would
store one copy of a message per label. metomail syncs All Mail once and reads
each message's labels through Gmail's ``X-GM-LABELS`` extension instead, then
mirrors them as tags.

The first run walks All Mail by UID range. Later runs ask only for messages
whose labels changed since the last run (CONDSTORE ``CHANGEDSINCE``), so a
label added or removed in Gmail's own UI shows up here as well.

System labels (``\\Inbox``, ``\\Sent`` …) are skipped: folder membership
already provides those tags.
"""

from __future__ import annotations

import contextlib
import imaplib
import json
import logging
import re
import time
from pathlib import Path
from typing import Any

from metomail.accounts import Account
from metomail.imap import _quote_mailbox, connect, decode_mutf7
from metomail.mbsync import local_folder
from metomail.notmuch import Notmuch, id_query, validate_message_id, validate_tag

log = logging.getLogger("metomail.gmail")

FETCH_BATCH = 500
STATE_FILE = ".metomail-gmail-labels.json"
INBOX_CACHE = ".metomail-gmail-inbox.json"
INBOX_LABEL = "\\Inbox"
INBOX_CHECK_EVERY = 24 * 3600
ID_BATCH = 1000

_SKIP_PREFIXES = ("\\", "[Gmail]", "[Google Mail]", "CATEGORY_")
_LABELS_RE = re.compile(rb"X-GM-LABELS \(((?:[^()\"]|\"(?:[^\"\\]|\\.)*\")*)\)")
_UID_RE = re.compile(rb"UID (\d+)")
_MODSEQ_RE = re.compile(rb"MODSEQ \((\d+)\)")
_MSGID_RE = re.compile(rb"Message-ID:\s*<([^>\r\n]+)>", re.IGNORECASE)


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

    def __init__(self, account: Account, nm: Notmuch, password: str):
        self.account = account
        self.nm = nm
        self.password = password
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
        inbox_uids: list[int] | None = None
        cache: dict[str, str] = {}
        conn = connect(self.account.imap, self.password)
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
            for low in range(start, upper + 1, FETCH_BATCH):
                self._fetch(conn, f"{low}:{min(low + FETCH_BATCH - 1, upper)}", None, new)
            modseq = int(state.get("modseq", 0))
            if modseq and highest and highest > modseq and start > 1:
                self._fetch(conn, f"1:{start - 1}", modseq, changed)

            if time.time() - float(state.get("inbox_checked", 0)) > INBOX_CHECK_EVERY:
                inbox_uids, cache = self._inbox_ids(conn, upper)
        finally:
            with contextlib.suppress(Exception):
                conn.logout()

        # Labels read for a message mbsync has not stored (a failed download)
        # cannot be applied; stop the cursor before it so it is read again.
        present = self._present(list(new))
        missing = [uid for mid, (uid, _, _) in new.items() if mid not in present]
        last_uid = (min(missing) - 1) if missing else max(int(state.get("last_uid", 0)), upper)

        known: set[str] = set(state.get("labels", []))
        updates = {m: v for m, v in {**new, **changed}.items() if m in present or m in changed}
        for _, tags, _ in updates.values():
            known |= tags
        self._apply(updates, known)
        if inbox_uids is not None:
            self._reconcile_inbox(set(cache.values()))
            self._write(self.cache_path, cache)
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
        args = [uid_set, items]
        if changed_since:
            args.append(f"(CHANGEDSINCE {changed_since})")
        try:
            typ, data = conn.uid("FETCH", *args)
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

    def _inbox_ids(self, conn: imaplib.IMAP4, upper: int) -> tuple[list[int], dict[str, str]]:
        """UIDs carrying the Inbox label, and their Message-IDs (cached)."""
        typ, data = conn.uid("SEARCH", "X-GM-LABELS", "\\Inbox")
        uids = [int(u) for u in (data[0] or b"").split()] if typ == "OK" and data else []
        uids = [u for u in uids if u <= upper]
        old = self._read(self.cache_path)
        cache = {str(u): old[str(u)] for u in uids if str(u) in old}
        todo = [u for u in uids if str(u) not in cache]
        for i in range(0, len(todo), ID_BATCH):
            chunk = todo[i : i + ID_BATCH]
            uid_set = ",".join(str(u) for u in chunk)
            try:
                typ, data = conn.uid(
                    "FETCH", uid_set, "(UID BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])"
                )
            except imaplib.IMAP4.error as exc:
                log.warning("Inbox FETCH failed: %s", exc)
                continue
            for item in data if typ == "OK" else []:
                if isinstance(item, tuple) and len(item) >= 2:
                    uid = _UID_RE.search(item[0])
                    mid = _message_id(item[1])
                    if uid and mid:
                        cache[uid.group(1).decode()] = mid
        return uids, cache

    def _present(self, message_ids: list[str]) -> set[str]:
        found: set[str] = set()
        for i in range(0, len(message_ids), 200):
            chunk = message_ids[i : i + 200]
            query = " or ".join(id_query(m) for m in chunk)
            found.update(self.nm.search_messages(query, 0, len(chunk) + 10, include_excluded=True))
        return found

    def _apply(self, updates: dict[str, tuple[int, set[str], bool]], known: set[str]) -> None:
        ops: list[tuple[list[str], list[str], str]] = []
        for message_id, (_, tags, inbox) in updates.items():
            add = sorted(tags | ({"inbox"} if inbox else set()))
            remove = sorted((known - tags) | (set() if inbox else {"inbox"}))
            ops.append((add, remove, id_query(message_id)))
        for i in range(0, len(ops), 5000):
            self.nm.tag_batch(ops[i : i + 5000])

    def _reconcile_inbox(self, wanted: set[str]) -> None:
        """Make local ``inbox`` tags equal Gmail's Inbox label."""
        local = set(self.nm.search_messages("*", 0, 10**8, include_excluded=True))
        tagged = set(self.nm.search_messages("tag:inbox", 0, 10**8, include_excluded=True))
        add = sorted((wanted & local) - tagged)
        remove = sorted(tagged - wanted)
        ops: list[tuple[list[str], list[str], str]] = [
            (["inbox"], [], id_query(m)) for m in add
        ] + [([], ["inbox"], id_query(m)) for m in remove]
        for i in range(0, len(ops), 5000):
            self.nm.tag_batch(ops[i : i + 5000])
        log.info("Gmail inbox for %s: %d added, %d removed", self.account.id, len(add), len(remove))


def _message_id(header: bytes) -> str | None:
    m = _MSGID_RE.search(header or b"")
    if not m:
        return None
    mid = m.group(1).decode("utf-8", errors="replace").strip()
    try:
        return validate_message_id(mid)
    except ValueError:
        return None


def _response_int(conn: imaplib.IMAP4, name: str) -> int:
    _typ, data = conn.response(name)
    try:
        return int(data[0]) if data and data[0] else 0
    except (TypeError, ValueError):
        return 0
