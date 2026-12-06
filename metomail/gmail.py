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
from metomail.notmuch import Notmuch, id_query, validate_message_id, validate_tag

log = logging.getLogger("metomail.gmail")

FETCH_BATCH = 500
STATE_FILE = ".metomail-gmail-labels.json"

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
    def __init__(self, account: Account, nm: Notmuch, password: str):
        self.account = account
        self.nm = nm
        self.password = password
        self.state_path: Path = nm.mail_dir / STATE_FILE

    def _load(self) -> dict[str, Any]:
        try:
            data: dict[str, Any] = json.loads(self.state_path.read_text())
            return data
        except (OSError, json.JSONDecodeError):
            return {}

    def _save(self, state: dict[str, Any]) -> None:
        tmp = self.state_path.with_name(self.state_path.name + ".tmp")
        tmp.write_text(json.dumps(state))
        tmp.replace(self.state_path)

    def run(self) -> dict[str, int]:
        all_mail = self.account.roles.get("all")
        if not all_mail:
            return {"scanned": 0, "changed": 0}
        started = time.time()
        state = self._load()
        conn = connect(self.account.imap, self.password)
        try:
            # HIGHESTMODSEQ is only reported once CONDSTORE is enabled.
            # UNVERIFIED against Gmail in this codebase's tests (no Gmail in CI).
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

            known_labels: set[str] = set(state.get("labels", []))
            new: dict[str, tuple[int, set[str]]] = {}
            changed: dict[str, tuple[int, set[str]]] = {}

            # New messages since the last run, by UID range.
            start = int(state.get("last_uid", 0)) + 1
            for low in range(start, max(start, uidnext or start), FETCH_BATCH):
                high = min(low + FETCH_BATCH - 1, (uidnext or low) - 1)
                self._fetch(conn, f"{low}:{high}", None, new)

            # Label changes on older messages.
            modseq = int(state.get("modseq", 0))
            if modseq and highest and highest > modseq and start > 1:
                self._fetch(conn, f"1:{start - 1}", modseq, changed)
        finally:
            with contextlib.suppress(Exception):
                conn.logout()

        # A message whose labels were read but which mbsync has not downloaded
        # yet (a first sync cut short, a download quota) cannot be tagged.
        # Stop the UID cursor before the first such message, so the next run
        # reads its labels again instead of skipping it for good.
        present = self._present(list(new))
        missing = [uid for mid, (uid, _) in new.items() if mid not in present]
        last_uid = (
            (min(missing) - 1)
            if missing
            else max(int(state.get("last_uid", 0)), (uidnext or 1) - 1)
        )
        changes = {
            mid: tags
            for mid, (_, tags) in {**new, **changed}.items()
            if mid in present or mid in changed
        }
        for tags in changes.values():
            known_labels |= tags
        self._apply(changes, known_labels)
        state.update(
            {
                "last_uid": last_uid,
                "modseq": highest or state.get("modseq", 0),
                "labels": sorted(known_labels),
            }
        )
        self._save(state)
        log.info(
            "Gmail labels for %s: %d messages updated in %.1fs",
            self.account.id,
            len(changes),
            time.time() - started,
        )
        return {"scanned": len(changes), "changed": len(changes)}

    def _present(self, message_ids: list[str]) -> set[str]:
        found: set[str] = set()
        for i in range(0, len(message_ids), 200):
            chunk = message_ids[i : i + 200]
            query = " or ".join(id_query(m) for m in chunk)
            found.update(self.nm.search_messages(query, 0, len(chunk) + 10, include_excluded=True))
        return found

    def _fetch(
        self,
        conn: imaplib.IMAP4,
        uid_set: str,
        changed_since: int | None,
        out: dict[str, tuple[int, set[str]]],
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
            m = _MSGID_RE.search(item[1] or b"")
            if not m:
                continue
            message_id = m.group(1).decode("utf-8", errors="replace").strip()
            try:
                validate_message_id(message_id)
            except ValueError:
                continue
            labels = parse_labels(item[0])
            uid = _UID_RE.search(item[0])
            if labels is None or uid is None:
                continue  # unreadable reply: leave this message's tags alone
            tags = {t for t in (label_to_tag(lab) for lab in labels) if t}
            out[message_id] = (int(uid.group(1)), tags)

    def _apply(self, changes: dict[str, set[str]], known: set[str]) -> None:
        ops: list[tuple[list[str], list[str], str]] = []
        for message_id, tags in changes.items():
            remove = sorted(known - tags)
            ops.append((sorted(tags), remove, id_query(message_id)))
        for i in range(0, len(ops), 5000):
            self.nm.tag_batch(ops[i : i + 5000])


def _response_int(conn: imaplib.IMAP4, name: str) -> int:
    _typ, data = conn.response(name)
    try:
        return int(data[0]) if data and data[0] else 0
    except (TypeError, ValueError):
        return 0
