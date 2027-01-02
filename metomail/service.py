"""Everything the API does with one account's mail.

``AccountService`` binds an account to its notmuch database and answers the
questions the UI asks: which threads match, what a thread contains, what goes
in the sidebar, which attachments a message has.
"""

from __future__ import annotations

import hashlib
import html
import json
import logging
import os
import re
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from email import policy as email_policy
from email.errors import HeaderParseError
from email.parser import BytesHeaderParser
from email.utils import getaddresses
from pathlib import Path
from typing import Any
from urllib.parse import quote

from metomail import mime
from metomail.accounts import Account, Accounts
from metomail.attachments import AttachmentText
from metomail.credentials import Credential
from metomail.localstore import Beside
from metomail.maildir import ROLE_TAGS, notmuch_for, role_folder
from metomail.mbsync import display_name, local_folder
from metomail.notmuch import (
    Notmuch,
    NotmuchError,
    escape_phrase,
    flatten,
    folder_query,
    id_of_file,
    id_query,
    ids_query,
    tag_query,
    validate_message_id,
    validate_tag,
    validate_thread_id,
)
from metomail.query import Translation, translate_query
from metomail.store import Store

log = logging.getLogger("metomail.service")

SYSTEM_TAGS = {
    "inbox",
    "unread",
    "sent",
    "draft",
    "flagged",
    "spam",
    "deleted",
    "replied",
    "passed",
    "signed",
    "encrypted",
    "attachment",
    "important",
    "archive",
    "new",
}

# Sidebar entries for folder roles, in display order.
VIEWS: tuple[tuple[str, str, str, str, str | None, bool], ...] = (
    # key,       label,       icon,             query,          count,          behind "More"
    ("inbox", "Inbox", "inbox", "tag:inbox", "unread", False),
    ("starred", "Starred", "star", "tag:flagged", None, False),
    ("sent", "Sent", "send", "tag:sent", None, False),
    ("drafts", "Drafts", "drafts", "tag:draft", "total", False),
    ("archive", "Archive", "archive", "tag:archive", None, True),
    ("all", "All Mail", "all_inbox", "*", None, True),
    ("spam", "Spam", "report", "tag:spam", "total", True),
    ("trash", "Trash", "delete", "tag:deleted", None, True),
)

SIZE_SCAN_FILES = 50_000
BACKGROUND_COUNTS = 2  # slow thread counts running at once, per account
# Characters of a query that names about a thousand messages by their documents:
# from there on notmuch counts messages slower than conversations.
NAMES_MANY = 20_000


class AccountService:
    def __init__(
        self,
        account: Account,
        accounts: Accounts,
        store: Store,
        kick: Callable[[], None] | None = None,
    ):
        self.account = account
        self.accounts = accounts
        self.store = store
        self.nm: Notmuch = notmuch_for(account, accounts)
        # What is in attached documents, for searching; None when switched off.
        self.documents: AttachmentText | None = None
        if accounts.settings.attachment_search:
            self.documents = AttachmentText(accounts.attachments(account.id))
        self._kick = kick
        self._counts: dict[str, tuple[float, int]] = {}
        self._counts_lock = threading.Lock()
        self._counting: set[str] = set()  # background thread counts in flight
        self._folders: tuple[float, list[str]] | None = None
        self.moved_beside: Beside = {}  # a local archive's (localstore.LocalClient)
        self.moved: set[str] = set()  # messages moved since the last look at the lists

    # --- plumbing ------------------------------------------------------------

    def list_anew_later(self, message_ids: Iterable[str]) -> None:
        """Remember that lists show these messages by a file that may be gone soon."""
        key = f"list-anew:{self.account.id}"
        noted = json.loads(self.store.get_meta(key) or "[]")
        self.store.set_meta(key, json.dumps(sorted({*noted, *message_ids})))

    def list_anew(self) -> None:
        """Make lists show them by a file they have."""
        key = f"list-anew:{self.account.id}"
        if noted := self.store.get_meta(key):
            try:
                self.nm.reindex(json.loads(noted))
            except NotmuchError as exc:  # the next sync tries again
                log.warning("Lists may show mail that is gone: %s", exc)
                return
            self.store.delete_meta(key)

    def kick(self) -> None:
        if self._kick:
            self._kick()

    def credential(self, kind: str = "imap") -> Credential:
        """Password or fresh OAuth token; raises ``oauth.OAuthError`` when there is none."""
        return self.accounts.credential(self.account, "smtp" if kind == "smtp" else "imap")

    _ADDRESS_PREFIX = re.compile(r"^[\w.@+'-]{1,64}$")

    def addresses(self, prefix: str, limit: int = 8) -> list[dict[str, str]]:
        """People to suggest for a recipient field: those you write to first,
        then those who write to you, matching what was typed so far."""
        prefix = prefix.strip().lower()
        if not self._ADDRESS_PREFIX.match(prefix):
            return []
        # notmuch splits addresses into words, and a wildcard only works on a
        # word ("priya@lum*" finds nothing): query by the first word, then
        # match the whole prefix here.
        word = re.split(r"[^\w]+", prefix)[0]
        if not word:
            return []
        scores: dict[str, tuple[int, str]] = {}
        for query, output, weight in (
            (f"tag:sent and (to:{word}* or cc:{word}*)", "recipients", 10),
            (f"from:{word}* and not tag:spam", "sender", 1),
        ):
            try:
                found = self.nm.json(
                    "address",
                    "--format=json",
                    f"--output={output}",
                    "--output=count",
                    "--deduplicate=address",
                    "--",
                    query,
                )
            except NotmuchError:
                continue
            for entry in found if isinstance(found, list) else []:
                address = str(entry.get("address", "")).strip()
                name = str(entry.get("name", "")).strip()
                own = {a.lower() for a in self.account.addresses}
                if "@" not in address or address.lower() in own:
                    continue
                words = [address.lower(), *name.lower().split()]
                if not any(w.startswith(prefix) for w in words) and not address.lower().startswith(
                    prefix
                ):
                    continue
                old_score, old_name = scores.get(address.lower(), (0, ""))
                scores[address.lower()] = (
                    old_score + weight * int(entry.get("count", 1) or 1),
                    old_name or name,
                )
        ranked = sorted(scores.items(), key=lambda kv: (-kv[1][0], kv[0]))[:limit]
        return [{"name": name, "address": address} for address, (_, name) in ranked]

    def translate(self, query: str) -> Translation:
        find = self.documents.find if self.documents else None
        return translate_query(query, me=self.account.addresses, find=find)

    def folder_names(self) -> list[str]:
        """Local Maildir folders, relative to the account's mail dir."""
        now = time.monotonic()
        if self._folders and now - self._folders[0] < 10:
            return self._folders[1]
        root = self.nm.mail_dir
        names: list[str] = []
        if root.is_dir():
            for dirpath, dirnames, _ in os.walk(root):
                dirnames[:] = sorted(
                    d for d in dirnames if not d.startswith(".") and d not in ("cur", "new", "tmp")
                )
                if os.path.isdir(os.path.join(dirpath, "cur")):
                    rel = os.path.relpath(dirpath, root)
                    if rel != ".":
                        names.append(rel.replace(os.sep, "/"))
        self._folders = (now, names)
        return names

    # --- counting ------------------------------------------------------------------

    def _count_threads(self, query: str, include_excluded: bool) -> tuple[int, bool]:
        """Thread counts are slow on large mailboxes (seconds), message counts
        are not. Answer with the message count at once, marked as an estimate,
        and compute the real figure in the background for next time."""
        key = f"{int(include_excluded)}:{query}"
        now = time.monotonic()
        with self._counts_lock:
            cached = self._counts.get(key)
        if cached and now - cached[0] < 300:
            return cached[1], True

        estimate = self.nm.count(query, include_excluded=include_excluded)
        if estimate < 2000:
            exact = self.nm.count(query, threads=True, include_excluded=include_excluded)
            with self._counts_lock:
                self._counts[key] = (now, exact)
            return exact, True

        def background() -> None:
            try:
                exact = self.nm.count(query, threads=True, include_excluded=include_excluded)
            except NotmuchError:
                return
            finally:
                with self._counts_lock:
                    self._counting.discard(key)
            if exact == 0 and estimate > 0:
                return  # counted against a database in flux; keep estimating
            with self._counts_lock:
                self._counts[key] = (time.monotonic(), exact)
                if len(self._counts) > 500:
                    for k in sorted(self._counts, key=lambda k: self._counts[k][0])[:100]:
                        del self._counts[k]

        # One count per query at a time, and only a few at once: every list
        # load of a big mailbox started another slow notmuch process, without
        # limit (robustness audit). A skipped count is asked for again later.
        with self._counts_lock:
            start = key not in self._counting and len(self._counting) < BACKGROUND_COUNTS
            if start:
                self._counting.add(key)
        if start:
            try:
                threading.Thread(target=background, daemon=True).start()
            except RuntimeError:  # no thread to be had: estimate, try again later
                with self._counts_lock:
                    self._counting.discard(key)
        if cached:
            return cached[1], True
        return estimate, False

    def _count_named(self, tr: Translation, threads: bool = True) -> tuple[int, bool]:
        """For a search that names many messages by what is attached to them.
        Then it is notmuch's message count that takes long (measured: 8 s for
        six words that are each in 6,500 documents; the thread count 0.7 s, and
        the ids of all the messages not much more)."""
        whole = f"{threads:d}{int(tr.include_excluded)}:{tr.query}".encode("utf-8", "replace")
        key = hashlib.sha256(whole).hexdigest()
        with self._counts_lock:
            counted, total = self._counts.get(key, (0.0, 0))
        if counted and time.monotonic() - counted < 300:
            return total, True
        try:
            if threads:
                total = self.nm.count(tr.query, threads=True, include_excluded=tr.include_excluded)
            else:
                every = 1 << 30
                total = len(self.nm.search_messages(tr.query, 0, every, tr.include_excluded))
        except NotmuchError as exc:  # the list itself is there
            log.warning("%s: a search is not counted: %s", self.account.id, exc)
            return 0, False
        with self._counts_lock:
            self._counts[key] = (time.monotonic(), total)
        return total, True

    def invalidate_counts(self) -> None:
        """Forget cached counts and the folder list; called after every sync."""
        with self._counts_lock:
            self._counts.clear()
        self._folders = None

    # --- listing -------------------------------------------------------------------

    def list_threads(
        self, query: str, page: int = 0, page_size: int = 50, conversation: bool = True
    ) -> dict[str, Any]:
        tr = self.translate(query)
        if tr.size_filtered:
            result = self._list_by_size(tr, page, page_size)
        elif conversation:
            rows = self.nm.search_threads(
                tr.query, page * page_size, page_size, tr.include_excluded
            )
            if len(tr.query) > NAMES_MANY:
                total, exact = self._count_named(tr)
            else:
                total, exact = self._count_threads(tr.query, tr.include_excluded)
            result = {
                "threads": [self._thread_row(t, tr) for t in rows],
                "total": max(total, page * page_size + len(rows)),
                "total_is_exact": exact,
            }
        else:
            result = self._list_messages(tr, page, page_size)
        result.update({"page": page, "page_size": page_size, "ignored": tr.ignored})
        if self.documents and tr.in_documents:
            if unsearched := self.documents.unsearched():
                result["unsearched"] = unsearched
            if self.documents.looking:
                result["looking"] = True
        if tr.too_common:
            result["too_common"] = True
        return result

    @staticmethod
    def _thread_row(t: dict[str, Any], tr: Translation) -> dict[str, Any]:
        return {
            "found_in": _found_in(tr, _matched_ids(t)),
            "thread_id": t.get("thread", ""),
            "subject": t.get("subject") or "(no subject)",
            "authors": _participants(t),
            "date_relative": t.get("date_relative", ""),
            "timestamp": t.get("timestamp", 0),
            "matched": t.get("matched", 0),
            "total": t.get("total", 0),
            "tags": sorted(t.get("tags", [])),
        }

    def _list_messages(self, tr: Translation, page: int, page_size: int) -> dict[str, Any]:
        ids = self.nm.search_messages(tr.query, page * page_size, page_size, tr.include_excluded)
        rows: list[dict[str, Any]] = []
        if ids:
            by_id = {
                m["id"]: m
                for m in self.nm.show(
                    ids_query(ids),
                    entire_thread=False,
                    body=False,
                    include_html=False,
                )
            }
            for mid in ids:
                m = by_id.get(mid)
                if not m:
                    continue
                headers = m.get("headers", {})
                rows.append(
                    {
                        "thread_id": mid,
                        "message_id": mid,
                        "found_in": _found_in(tr, [mid]),
                        "subject": headers.get("Subject") or "(no subject)",
                        "authors": headers.get("From", ""),
                        "date_relative": m.get("date_relative", ""),
                        "timestamp": m.get("timestamp", 0),
                        "matched": 1,
                        "total": 1,
                        "tags": sorted(m.get("tags", [])),
                    }
                )
        if len(tr.query) > NAMES_MANY:
            total, exact = self._count_named(tr, threads=False)
        else:
            total, exact = self.nm.count(tr.query, include_excluded=tr.include_excluded), True
        total = max(total, page * page_size + len(rows))
        return {"threads": rows, "total": total, "total_is_exact": exact}

    def _list_by_size(self, tr: Translation, page: int, page_size: int) -> dict[str, Any]:
        """notmuch has no size index, so size searches stat message files.

        Bounded to the newest SIZE_SCAN_FILES files; when that bound is hit the
        result says ``truncated`` rather than pretending to be complete.
        """
        lo = tr.min_size or 0
        hi = tr.max_size if tr.max_size is not None else float("inf")
        files = self.nm.search_files(
            tr.query, limit=SIZE_SCAN_FILES, include_excluded=tr.include_excluded
        )
        matched_ids: list[str] = []
        seen: set[str] = set()
        for path in files:
            try:
                size = os.path.getsize(path)
            except OSError:
                continue
            if lo <= size <= hi:
                mid = id_of_file(path)
                if mid and mid not in seen:
                    seen.add(mid)
                    matched_ids.append(mid)
        page_ids = matched_ids[page * page_size : (page + 1) * page_size]
        rows: list[dict[str, Any]] = []
        if page_ids:
            query = ids_query(page_ids)
            rows = [
                self._thread_row(t, tr)
                for t in self.nm.search_threads(query, 0, page_size, include_excluded=True)
            ]
        return {
            "threads": rows,
            "total": len(matched_ids),
            "total_is_exact": True,
            "truncated": len(files) >= SIZE_SCAN_FILES,
        }

    def snippets(self, thread_ids: list[str], length: int = 160) -> dict[str, str]:
        out: dict[str, str] = {}
        for tid in thread_ids:
            validate_thread_id(tid)
        if not thread_ids:
            return out
        query = " or ".join(f"thread:{tid}" for tid in thread_ids)
        id_to_thread = self._message_thread_map(thread_ids)
        # Only the newest message of each thread is shown: loading whole
        # threads with their HTML (up to 200 of them) cost far more than a
        # line each needs (robustness audit). Message ids alone are cheap.
        newest: dict[str, str] = {}
        ids = self.nm.json(
            "search",
            "--format=json",
            "--output=messages",
            "--sort=newest-first",
            "--exclude=false",
            "--",
            query,
        )
        for mid in ids if isinstance(ids, list) else []:
            owner = id_to_thread.get(str(mid))
            if owner and owner not in newest:
                newest[owner] = str(mid)
        if not newest:
            return out
        raw = self.nm.json(
            "show",
            "--format=json",
            "--entire-thread=false",
            "--body=true",
            "--include-html",
            "--exclude=false",
            "--",
            ids_query(newest.values()),
        )
        for msg in flatten(raw):
            owner = id_to_thread.get(str(msg.get("id", "")))
            if not owner or newest.get(owner) != msg.get("id"):
                continue
            text = _snippet_text(msg.get("body", []))
            if text:
                out[owner] = text[:length]
        return out

    def _message_thread_map(self, thread_ids: list[str]) -> dict[str, str]:
        mapping: dict[str, str] = {}
        rows = self.nm.json(
            "search",
            "--format=json",
            "--output=summary",
            "--exclude=false",
            "--",
            " or ".join(f"thread:{t}" for t in thread_ids),
        )
        for row in rows if isinstance(rows, list) else []:
            q = (row.get("query") or [None])[0] or ""
            for m in re.finditer(r'id:("(?:[^"]|"")*"|\S+)', q):
                mid = m.group(1)
                if mid.startswith('"'):
                    mid = mid[1:-1].replace('""', '"')
                mapping[mid] = row.get("thread", "")
        return mapping

    # --- reading -------------------------------------------------------------------

    def get_thread(self, thread_id: str, without_files: bool = False) -> dict[str, Any] | None:
        """A conversation. ``without_files``: its text as the reader shows it
        minus the attachments, for agents (see _format)."""
        validate_thread_id(thread_id)
        messages = self.nm.show(f"thread:{thread_id}")
        if not messages:
            return None
        messages.sort(key=lambda m: m.get("timestamp", 0))
        tags: set[str] = set()
        for m in messages:
            tags.update(m.get("tags", []))
        return {
            "thread_id": thread_id,
            "subject": messages[0].get("headers", {}).get("Subject") or "(no subject)",
            "tags": sorted(tags),
            "messages": [self._format(m, without_files) for m in messages],
        }

    def get_message(self, message_id: str) -> dict[str, Any] | None:
        messages = self.nm.show(id_query(message_id), entire_thread=False)
        msg = next((m for m in messages if m.get("id") == message_id), None)
        if msg is None:
            return None
        return {
            "thread_id": message_id,
            "subject": msg.get("headers", {}).get("Subject") or "(no subject)",
            "tags": sorted(msg.get("tags", [])),
            "messages": [self._format(msg)],
        }

    def _format(self, msg: dict[str, Any], without_files: bool = False) -> dict[str, Any]:
        """A message for the reader. ``without_files``: body_text leaves out
        text parts that carry a file name (an "inline" .txt from Apple Mail is
        shown in the reader but is a file, whose content an agent without the
        HTTP API must not get), unless the message has no other text."""
        headers = msg.get("headers", {})
        html_parts: list[str] = []
        text_parts: list[str] = []
        filed_text: list[str] = []  # a single-part message's named text, when without_files
        single = _single_part(msg.get("body", []))
        calendar_parts: list[str] = []
        attachments = False
        needs_raw = False

        # What the reader sees, in order: ("html" | "text", content). A text
        # part with an HTML alternative is left out of it, but still quoted.
        shown: list[tuple[str, str]] = []

        for part, covered in _body_parts(msg.get("body", [])):
            ctype = part.get("content-type", "")
            if ctype == _FORWARDED:
                text_parts.append(part["text"])
                shown.append(("html", part["html"]))
                continue
            if _is_attachment(part) or part.get("filename"):
                attachments = True
                if str(part.get("filename", "")).lower().endswith(".ics"):
                    needs_raw = True
            content = part.get("content")
            if without_files and ctype in ("text/plain", "text/html") and _is_file(part):
                # A file, as the reader's file list sees it: its content stays
                # out of what an agent reads, unless it is the whole message.
                if isinstance(content, str) and single and not _is_attachment(part):
                    filed_text.append(
                        content
                        if ctype == "text/plain"
                        else html_to_text(content[: QUOTABLE_TEXT * 4])
                    )
                continue
            if ctype == "text/html" and part.get("content-disposition") != "attachment":
                html_parts.append(part.get("content", ""))
                if isinstance(content, str):
                    shown.append(("html", content))
            elif ctype == "text/plain" and part.get("content-disposition") != "attachment":
                text_parts.append(part.get("content", ""))
                if isinstance(content, str) and not covered:
                    shown.append(("text", content))
            elif ctype in ("text/calendar", "application/ics"):
                if isinstance(part.get("content"), str):
                    calendar_parts.append(part["content"])
                else:
                    needs_raw = True
        message_id = msg.get("id", "")
        # Plain text beside the HTML (a note above a forwarded newsletter, a
        # list footer) is shown with it, not dropped.
        body_html = (
            "\n".join(
                c if kind == "html" else f'<div style="white-space:pre-wrap">{html.escape(c)}</div>'
                for kind, c in shown
            )
            if html_parts
            else ""
        )
        raw = None
        if (body_html and "cid:" in body_html.lower()) or needs_raw:
            try:
                raw = mime.parse_raw(self.nm.raw(message_id))
            except (NotmuchError, ValueError):
                raw = None
        if body_html:
            base = f"/api/accounts/{self.account.id}/inline?id={quote(message_id, safe='')}&cid="
            body_html = mime.inline_cid_images(
                body_html, raw, lambda cid: base + quote(cid, safe="")
            )
            body_html = mime.strip_charset_meta(body_html)

        events: list[dict[str, Any]] = []
        for content in calendar_parts:
            events.extend(mime.parse_ics_events(content))
        if not events and raw is not None and needs_raw:
            events = mime.calendar_events_from_raw(raw)

        body_text = "\n".join(p for p in text_parts if isinstance(p, str))
        if not body_text.strip() and html_parts:
            # HTML-only mail: replies and forwards quote body_text, and quoted
            # nothing at all (compose audit).
            source = "\n".join(p for p in html_parts if isinstance(p, str))
            body_text = html_to_text(source[: QUOTABLE_TEXT * 4])[:QUOTABLE_TEXT]
        if without_files and not body_text.strip() and filed_text:
            # A message that is nothing but one named inline text part (some
            # gateways send one): that text is the message, not a file beside it.
            body_text = "\n".join(filed_text)
        date = headers.get("Date", "")
        sender = _addresses(headers.get("From", ""))
        out: dict[str, Any] = {
            "id": message_id,
            # Parsed here, not in the browser: a display name such as
            # "<boss@example.com>" must never be mistaken for the address.
            "sender": sender[0] if sender else {"name": "", "email": ""},
            "to_list": _addresses(headers.get("To", "")),
            "cc_list": _addresses(headers.get("Cc", "")),
            "reply_to_list": _addresses(headers.get("Reply-To", "")),
            "from": headers.get("From", ""),
            "to": headers.get("To", ""),
            "cc": headers.get("Cc", ""),
            "reply_to": headers.get("Reply-To", ""),
            "date": date,
            "timestamp": mime.timestamp_from_date(date, msg.get("timestamp", 0)),
            "subject": headers.get("Subject", ""),
            "tags": sorted(msg.get("tags", [])),
            "body_html": body_html,
            "body_text": body_text,
            "has_attachment": attachments,
        }
        if events:
            out["calendar_events"] = events
        return out

    # --- parts ---------------------------------------------------------------------

    def _raw_message(self, message_id: str) -> mime.EmailMessage | None:
        validate_message_id(message_id)
        data = self.nm.raw(message_id)
        return mime.parse_raw(data) if data.strip() else None

    def reply_references(self, message_id: str) -> str:
        """The References header for a reply to ``message_id``: its own
        References (or In-Reply-To) and then its Message-ID, valid ids only,
        the first and the last kept when the chain is long (RFC 5322 3.6.4).
        Replies carried the parent's id alone, which broke threading in
        clients that follow References (compose audit)."""
        validate_message_id(message_id)
        if not _usable_id(message_id) or "<" in message_id or ">" in message_id:
            return ""
        own = f"<{message_id}>"
        head = BytesHeaderParser().parsebytes(self.nm.raw(message_id))
        chain = str(head.get("References") or head.get("In-Reply-To") or "")
        found = (f"<{t}>" for t in _BRACKETED.findall(chain) if _usable_id(t))
        ids = list(dict.fromkeys(i for i in found if i != own))
        ids.append(own)
        if len(ids) > MAX_REFERENCES:
            ids = ids[:1] + ids[-(MAX_REFERENCES - 1) :]
        return " ".join(ids)

    def draft(self, message_id: str) -> dict[str, Any] | None:
        """A saved draft as the fields to continue writing it with, or None
        when ``message_id`` is not a draft, or is one already in Trash (a sent
        draft keeps its \\Draft flag there, and must not be sent again)."""
        found = self.get_message(message_id)
        tags = found["tags"] if found else []
        if found is None or "draft" not in tags or "deleted" in tags:
            return None
        raw = self._raw_message(message_id)
        if raw is None:
            return None

        def header(name: str) -> str:
            # As it stands in the message, 8-bit bytes read as UTF-8, and
            # bounded: parsing a sender's header in full (thousands of encoded
            # words) took gigabytes. Too long is refused, never cut: a cut
            # would drop recipients, or end an address in another domain.
            value = next((v for k, v in raw.raw_items() if k.lower() == name.lower()), "")
            # Unfolded, as the policy itself does before parsing a header.
            value = "".join(mime.unescape_header(str(value)).splitlines())
            if len(value) > DRAFT_HEADER:
                raise DraftUnreadable(
                    f"This draft's {name} is too long to continue here; "
                    "open it in another mail program"
                )
            return value

        def people(name: str) -> list[str]:
            value = header(name)
            if not value.strip():
                return []
            # The email package's own header parser (the policy the message was
            # read with): it reads comments
            # ("Smith (Sales, EMEA) <s@x>"), trailing commas, groups and encoded
            # names. getaddresses on the raw text returned nothing at all for
            # such a field on Python 3.15 (strict), and the recipients were lost.
            try:
                addresses = email_policy.default.header_factory(name, value).addresses
            except RecursionError as exc:
                raise DraftUnreadable(f"This draft's {name} cannot be read back") from exc
            except (ValueError, IndexError, TypeError, AttributeError, HeaderParseError) as exc:
                raise DraftUnreadable(f"This draft's {name} cannot be read back") from exc
            out = []
            for a in addresses:
                display = " ".join(str(a.display_name).split())
                spec = str(a.addr_spec).strip()
                if a.domain:
                    out.append(f"{display} <{spec}>" if display else spec)
                elif display or spec:
                    # Unfinished ("carol"): kept as written, so the editor shows
                    # it and refuses it, rather than sending to fewer people. No
                    # quotes: a stray one would merge it with the next entry.
                    out.append(" ".join(p for p in (display, spec) if p).replace('"', ""))
            return out

        # Only ids a reply may carry: anything else would make sending fail.
        def ids(value: str) -> list[str]:
            return [f"<{t}>" for t in _BRACKETED.findall(value) if _usable_id(t)]

        files = mime.list_attachments(raw)
        text = _written_text(raw, files)

        parent = ids(header("In-Reply-To"))
        chain = ids(header("References"))[-MAX_REFERENCES:]
        return {
            "id": message_id,
            "to": people("To"),
            "cc": people("Cc"),
            "bcc": people("Bcc"),
            # One line: a U+2028 or an encoded CR in a draft's subject could
            # not be sent, and the editor would not show why.
            "subject": " ".join(found["messages"][0]["subject"].splitlines()),
            "body": text,
            "in_reply_to": parent[0] if parent else None,
            "references": " ".join(chain) or None,
            "has_attachment": bool(files),
            "source": self._draft_source(message_id),
        }

    def _draft_source(self, message_id: str) -> str:
        """The view to move a draft out of: its account's Drafts folder, or the
        folder that actually holds it (another client may keep drafts in a
        folder of its own, and a move from Drafts would find nothing)."""
        drafts = role_folder(self.account, "drafts")
        root = self.nm.mail_dir
        held: set[str] = set()
        for m in self.nm.show(
            id_query(message_id), entire_thread=False, body=False, include_html=False
        ):
            files = m.get("filename") or []
            for f in files if isinstance(files, list) else [files]:
                try:
                    rel = Path(f).relative_to(root)
                except ValueError:
                    continue
                if len(rel.parts) >= 3:
                    held.add("/".join(rel.parts[:-2]))
        if not held or (drafts and drafts in held):
            return "drafts"
        return f"folder:{sorted(held)[0]}"

    def raw_bytes(self, message_id: str) -> bytes:
        validate_message_id(message_id)
        return self.nm.raw(message_id)

    def attachments(self, message_id: str) -> list[dict[str, Any]]:
        raw = self._raw_message(message_id)
        return mime.list_attachments(raw) if raw else []

    def attachment(self, message_id: str, index: int) -> tuple[bytes, str] | None:
        raw = self._raw_message(message_id)
        if raw is None:
            return None
        part = mime.get_part(raw, index)
        if part is None:
            return None
        data = mime.part_bytes(part)
        if not data and part.get_content_type() == "message/rfc822":
            return None  # nested too deeply to serialise: say so, not an empty file
        return data, mime.attachment_name(part)

    def inline_image(self, message_id: str, content_id: str) -> tuple[bytes, str] | None:
        raw = self._raw_message(message_id)
        if raw is None:
            return None
        part = mime.find_inline(raw, content_id)
        if part is None:
            return None
        return mime.part_bytes(part), mime.safe_media_type(part.get_content_type())

    # --- sidebar -------------------------------------------------------------------

    def sidebar(self) -> dict[str, Any]:
        roles = self.account.roles
        present = []
        for key, label, icon, query, count_type, more in VIEWS:
            # Views backed by a folder role only appear when the account has it.
            if key in ("archive", "spam", "trash", "sent", "drafts") and not roles.get(key):
                continue
            if key == "archive" and self.account.topology == "allmail":
                continue
            present.append((key, label, icon, query, count_type, more))

        queries: list[str] = []
        for _, _, _, query, count_type, _ in present:
            if count_type == "unread":
                queries.append(f"{query} and tag:unread")
            elif count_type == "total":
                queries.append(query)

        role_folders = {role_folder(self.account, r) for r in roles}
        folders = [
            f
            for f in self.folder_names()
            if f not in role_folders
            and not (self.account.topology == "allmail" and f.startswith("["))
        ]
        for f in folders:
            queries.append(f"{folder_query(f)} and tag:unread")

        all_tags = self.nm.tags()
        settings = self.label_settings()
        labels = [t for t in all_tags if t not in SYSTEM_TAGS]
        for t in labels:
            queries.append(f"{tag_query(t)} and tag:unread")
        counts = iter(self.nm.count_batch(queries, include_excluded=False))

        views = []
        for key, label, icon, query, count_type, more in present:
            count = next(counts) if count_type in ("unread", "total") else 0
            views.append(
                {
                    "key": key,
                    "label": label,
                    "icon": icon,
                    "query": query,
                    "count": count,
                    "more": more,
                }
            )
        folder_rows = [
            {
                "name": f,
                "display": display_name(self.account, f),
                "query": folder_query(f),
                "unread": next(counts),
            }
            for f in folders
        ]
        label_rows = []
        for t in labels:
            s = settings.get(t, {})
            label_rows.append(
                {
                    "name": t,
                    "query": tag_query(t),
                    "unread": next(counts),
                    "visibility": s.get("list_visibility", "show"),
                    "message_visibility": s.get("message_visibility", "show"),
                }
            )
        return {"views": views, "folders": folder_rows, "labels": label_rows}

    # --- labels --------------------------------------------------------------------

    def label_settings(self) -> dict[str, dict[str, str]]:
        rows = self.store.query(
            "SELECT tag, list_visibility, message_visibility FROM label_settings WHERE account = ?",
            (self.account.id,),
        )
        return {
            r["tag"]: {
                "list_visibility": r["list_visibility"],
                "message_visibility": r["message_visibility"],
            }
            for r in rows
        }

    def set_label_setting(self, tag: str, key: str, value: str) -> None:
        validate_tag(tag)
        allowed = {
            "list_visibility": ("show", "hide", "unread"),
            "message_visibility": ("show", "hide"),
        }
        if key not in allowed or value not in allowed[key]:
            raise ValueError("Invalid label setting")
        self.store.execute(
            "INSERT INTO label_settings (account, tag) VALUES (?, ?) "
            "ON CONFLICT(account, tag) DO NOTHING",
            (self.account.id, tag),
        )
        self.store.execute(
            f"UPDATE label_settings SET {key} = ? WHERE account = ? AND tag = ?",  # noqa: S608
            (value, self.account.id, tag),
        )

    def rename_label(self, old: str, new: str) -> None:
        validate_tag(old)
        validate_tag(new)
        if old in SYSTEM_TAGS or new in SYSTEM_TAGS:
            # Renaming "unread" away would mark every message read on the server.
            raise ValueError("System labels cannot be renamed")
        self.nm.tag(tag_query(old), add=[new], remove=[old])
        self.store.execute(
            "UPDATE OR REPLACE label_settings SET tag = ? WHERE account = ? AND tag = ?",
            (new, self.account.id, old),
        )

    def delete_label(self, tag: str) -> None:
        validate_tag(tag)
        if tag in SYSTEM_TAGS:
            raise ValueError("System labels cannot be deleted")
        self.nm.tag(tag_query(tag), remove=[tag])
        self.store.execute(
            "DELETE FROM label_settings WHERE account = ? AND tag = ?", (self.account.id, tag)
        )

    # --- selection -----------------------------------------------------------------

    def message_ids(
        self,
        thread_ids: list[str] | None = None,
        message_ids: list[str] | None = None,
        query: str | None = None,
        within: str | None = None,
        limit: int = 10_000,
    ) -> list[str]:
        """Resolve a selection into message ids.

        ``within`` narrows threads to the messages that matter for an action,
        e.g. archiving a thread only needs its messages that are in the inbox.
        """
        parts: list[str] = []
        if thread_ids:
            parts.append(" or ".join(f"thread:{validate_thread_id(t)}" for t in thread_ids))
        if message_ids:
            parts.append(ids_query(message_ids))
        found: list[str] = []
        if query is not None:
            tr = self.translate(query)
            if tr.query == "*":
                # An all-unsupported query translates to "every message"; an
                # action must never be aimed at that by accident.
                raise ValueError("Refusing to act on every message; narrow the search")
            if tr.size_filtered:  # which notmuch knows nothing of
                raise ValueError("A search by size cannot be acted on as a whole")
            # Only what the list shows for it: without Spam and Trash, as a rule.
            full = f"({tr.query}) and ({within})" if within else tr.query
            found = self.nm.search_messages(full, 0, limit, tr.include_excluded)
        if parts:
            full = " or ".join(f"({p})" for p in parts)
            if within:
                full = f"({full}) and ({within})"
            found += self.nm.search_messages(full, 0, limit, include_excluded=True)
        return list(dict.fromkeys(found))[:limit]


# --- helpers -------------------------------------------------------------------------


def _addresses(header: str) -> list[dict[str, str]]:
    out = []
    for name, addr in getaddresses([header]):
        if "@" in addr:
            out.append({"name": name.strip(), "email": addr.strip().lower()})
    return out


_ID_TERM = re.compile(r'id:(?:"((?:[^"]|"")*)"|(\S+))')


def _matched_ids(thread: dict[str, Any]) -> list[str]:
    """The messages of a listed thread that match: notmuch gives a query for them."""
    queries = thread.get("query") or [None]
    found = _ID_TERM.findall(queries[0] or "")
    return [quoted.replace('""', '"') or plain for quoted, plain in found]


def _found_in(tr: Translation, message_ids: Iterable[str]) -> dict[str, Any] | None:
    """The attached documents that listed messages were found by: of their
    documents, those with the most words of the search."""
    found = [
        (words, name or "a document without a name", mid)
        for mid in message_ids
        for name, words in tr.attached.get(mid, {}).items()
    ]
    if not found:
        return None
    most = max(words for words, _, _ in found)
    best = [(name, mid) for words, name, mid in found if words == most]
    return {
        "names": list(dict.fromkeys(name for name, _ in best))[:10],
        "total": len(best),
        "messages": list(dict.fromkeys(mid for _, mid in best)),
    }


def _participants(thread: dict[str, Any]) -> str:
    """notmuch puts "| " after the authors of the matching messages, before those
    of the others; to a reader all are participants. It puts none when every
    message matches, and a name can hold one of its own ("Shop | News")."""
    authors = str(thread.get("authors", ""))
    if thread.get("matched", 0) >= thread.get("total", 0):
        return authors
    return re.sub(r"(?<!\s)\| ", ", ", authors, count=1)


# Characters of a body that a snippet is made from: enough for the ~200 shown,
# and a bound on work done on sender-controlled HTML.
SNIPPET_SOURCE = 32_000
SNIPPET_TAGS = 10_000
QUOTABLE_TEXT = 500_000  # characters of an HTML-only body offered as text
# Whatever sits between angle brackets: linear, as the class excludes both
# brackets. An id pattern with "@" in the middle took quadratic time on a long
# "<@@@..." header and froze the server for its length (round-5 review).
_BRACKETED = re.compile(r"<([^<>]*)>")
MAX_REFERENCES = 20
DRAFT_HEADER = 20_000  # characters of a draft's To, Cc or Bcc read back


def _written_text(raw: mime.EmailMessage, files: list[dict[str, Any]]) -> str:
    """Every part is the body or a file, never neither: the files are those
    Forward would attach (mime.list_attachments, an "inline" CSV from Apple
    Mail included), and the body is the text the sender wrote."""
    listed = {f["index"] for f in files}
    text, markup = "", ""
    for index, part, inside in mime.iter_parts(raw):
        if inside or part.is_multipart() or index in listed:
            continue
        kind = part.get_content_type()
        if kind == "text/plain" and not text:
            text = mime.part_text(part)
        elif kind == "text/html" and not markup:
            markup = mime.part_text(part)
    if not text.strip() and markup:
        text = html_to_text(markup[: QUOTABLE_TEXT * 4])[:QUOTABLE_TEXT]
    return text


class DraftUnreadable(ValueError):
    """A draft that cannot be continued in the editor (answered as a 400)."""


MAX_ID_LENGTH = 250  # longer ones would put References lines past RFC 5322's 998


def _usable_id(token: str) -> bool:
    """A msg-id that sending accepts (text on both sides of an "@", no space),
    checked with string methods: linear, and an id sending would refuse made
    the whole reply unsendable."""
    local, at, domain = token.rpartition("@")
    return (
        0 < len(token) <= MAX_ID_LENGTH
        and bool(at and local and domain)
        and not any(c.isspace() or c in "<>" for c in token)
    )


# The start of a tag or comment; "a < b" is none.
_MARKUP_RE = re.compile(r"<(?:(!--)|[a-z/!?])", re.IGNORECASE | re.ASCII)
# A tag with its attributes: a ">" within quotes does not end it. Possessive, or a
# quote that never closes would be looked for again from every tag before it.
# An attribute's name can begin with "=", and what follows is then no value.
# The blanks are HTML's: a vertical tab is a letter of a name there.
_TAG_RE = re.compile(
    r"<(/?)([a-z][^ \t\n\r\f/>]*+)"
    r"((?:[ \t\n\r\f/]++|[^ \t\n\r\f/>][^ \t\n\r\f/>=]*+"
    r"(?:[ \t\n\r\f]*+=[ \t\n\r\f]*+(?:\"[^\"]*+\"|'[^']*+'|(?![\"'])[^ \t\n\r\f>]*+)"
    r"|(?![ \t\n\r\f]*+=)))*+)>",
    re.IGNORECASE | re.ASCII,
)
_UNFINISHED_RE = re.compile(r"</?[a-z]", re.IGNORECASE | re.ASCII)  # not "</\u00e9>"
# "&#65;" with more digits than any character has: int() refuses 4,300 of them.
_LONG_NUMBER_RE = re.compile(r"(?<=&#)0*(?=[0-9])([0-9]{1,8})[0-9]*+")
_COMMENT_END = re.compile(r"(?:(?<=<!--)-?|--!?)>")  # "<!-->" is a whole one
# Elements whose text is not shown, and those that show it as it is written. ASCII,
# or "\u017f" would count as an "s". In a picture they are elements like others, and
# end with it at the latest.
_UNSEEN = ("style", "script", "title", "iframe", "noembed", "noframes")
_AS_WRITTEN = ("textarea", "xmp")
_NAME_ENDS = r"(?=[ \t\n\r\f/>]|\Z)"
_UNSEEN_END, _UNSEEN_END_IN_SVG = (
    {
        name: re.compile(rf"{or_at}</{name}{_NAME_ENDS}[^>]*+(?:>|\Z)", re.IGNORECASE | re.ASCII)
        for name in (*_UNSEEN, *_AS_WRITTEN)
    }
    for or_at in ("", rf"(?=</svg{_NAME_ENDS})|")
)
_HEADINGS = frozenset(f"h{n}" for n in range(1, 7))
# What ends a line of text, and what only keeps the words beside it apart.
_LINE_STARTS = frozenset({"br", "p", "div", "blockquote", "pre", "hr"})
_LINE_ENDS = _HEADINGS | {"br", "p", "div", "blockquote", "pre", "li", "tr", "table", "ul", "ol"}
_APART = _HEADINGS | frozenset(
    "address article aside button caption center dd details dl dt fieldset figcaption figure "  # noqa: SIM905
    "footer form header img legend li main nav ol option section summary table td th tr ul".split()
)
_BLOCK_STYLE_RE = re.compile(
    r"\bdisplay\s*:\s*(?:block|flex|grid|list-item|table)", re.IGNORECASE | re.ASCII
)
_HREF_RE = re.compile(r"\bhref\s*=\s*(\"[^\"]*|'[^']*|[^\s\"']+)", re.IGNORECASE | re.ASCII)
# A <blockquote> that holds what a reply quotes, as mail programs mark it. Others
# are for the looks: Gmail indents with one that has no border.
_CITES_RE = re.compile(r"\btype\s*=\s*[\"']?cite\b|\w_quote\b", re.IGNORECASE | re.ASCII)
_BORDERLESS_RE = re.compile(r"\bborder:\s*none", re.IGNORECASE | re.ASCII)


def html_to_text(
    markup: str, quotes: bool = True, most: int | None = None, tags: int | None = None
) -> str:
    """The text a browser shows for an HTML fragment, in time linear in its length.

    Without ``quotes``, what a reply quotes is left out. ``most`` characters of
    text or ``tags`` tags are enough, for a preview.
    """
    out: list[str] = []
    i = size = seen = in_svg = in_quote = link_end = 0
    link = ""  # where the last one leads
    blocks: dict[str, list[bool]] = {}  # open elements by name; which are blocks by their style
    while m := _MARKUP_RE.search(markup, i):
        if not in_quote:
            out.append(markup[i : m.start()])
            size += m.start() - i
        seen += 1
        if (most and size >= most) or (tags and seen > tags):
            break
        if m.group(1):  # a comment
            end = _COMMENT_END.search(markup, m.end())
            if not end:
                break  # as with all that follows: nothing after it is shown
            i = end.end()
            continue
        tag = _TAG_RE.match(markup, m.start())
        if not tag:
            i = markup.find(">", m.start()) + 1
            if not i or _UNFINISHED_RE.match(markup, m.start()):
                break
            continue  # <!DOCTYPE>, <![endif]>, <?xml?>, </>
        i = tag.end()
        closes, name, rest = tag.group(1), tag.group(2).lower(), tag.group(3)
        empty = rest.endswith("/")
        if name in _UNSEEN_END and not closes and not (in_svg and empty):
            out.append(" ")
            end = (_UNSEEN_END_IN_SVG if in_svg else _UNSEEN_END)[name].search(markup, i)
            if name in _AS_WRITTEN and not in_quote:
                text = markup[i : end.start() if end else len(markup)]
                out += text.replace("&", "&amp;") if name == "xmp" else text, " "
            if not end:
                break
            i = end.end()
        elif name == "svg" and not empty:
            in_svg = max(0, in_svg - 1) if closes else in_svg + 1
        elif name == "blockquote" and not quotes:
            if closes:
                in_quote = max(0, in_quote - 1)
            elif in_quote or (_CITES_RE.search(rest) and not _BORDERLESS_RE.search(rest)):
                in_quote += 1
        opened = blocks.get(name)
        if closes:
            block = bool(opened and opened.pop())
        else:
            block = bool(_BLOCK_STYLE_RE.search(rest))
            if block or opened:
                blocks.setdefault(name, []).append(block)
        if name in (_LINE_ENDS if closes else _LINE_STARTS):
            out.append("\n")
        elif name in _APART or block:
            out.append(" ")
        elif name == "a" and not closes:
            before, link = link, href[1].strip("\"'") if (href := _HREF_RE.search(rest)) else ""
            if link_end == tag.start() and link != before:  # a menu, or Yes, No and Maybe
                out.append(" ")
        if name == "a" and closes:
            link_end = i
    else:
        if not in_quote:
            out.append(markup[i:])
    text = html.unescape(_LONG_NUMBER_RE.sub(r"\1", "".join(out))).replace("\xa0", " ")
    rows = [" ".join(row.split()) for row in text.splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(rows)).strip()


_FORWARDED = "x-metomail/forwarded"
_FORWARD_HEADERS = ("From", "Date", "Subject", "To", "Cc")


def _body_parts(parts: Any) -> Iterator[tuple[dict[str, Any], dict[str, Any] | None]]:
    """(part, covered) for every part notmuch show lists, depth first, without
    recursion; ``covered``: the multipart/alternative it is in, if that offers HTML.

    An email forwarded inline (message/rfc822 with an inline disposition) is
    neither an attachment nor body text to notmuch: it was shown nowhere.
    It comes out as a forwarded-message header, then its own parts."""
    stack: list[tuple[Any, dict[str, Any] | None]] = (
        [(p, None) for p in reversed(parts)] if isinstance(parts, list) else []
    )
    while stack:
        part, covered = stack.pop()
        if not isinstance(part, dict):
            continue
        ctype = str(part.get("content-type", ""))
        content = part.get("content")
        if ctype == "message/rfc822" and part.get("content-disposition") == "inline":
            inner = content[0] if isinstance(content, list) and content else None
            if isinstance(inner, dict):
                yield _forward_header(inner.get("headers")), None
                body = inner.get("body")
                if isinstance(body, list):
                    stack.extend((p, None) for p in reversed(body))
            continue
        yield part, covered
        if ctype.startswith("multipart/") and isinstance(content, list):
            richer = ctype == "multipart/alternative" and any(
                isinstance(c, dict)
                and (
                    c.get("content-type") == "text/html"
                    or str(c.get("content-type", "")).startswith("multipart/")
                )
                for c in content
            )
            inside = covered or (part if richer else None)
            stack.extend((c, inside) for c in reversed(content))


def _forward_header(headers: Any) -> dict[str, Any]:
    fields = headers if isinstance(headers, dict) else {}
    lines = [(k, str(fields[k])) for k in _FORWARD_HEADERS if fields.get(k)]
    text = "\n".join(["---------- Forwarded message ----------", *(f"{k}: {v}" for k, v in lines)])
    rows = "".join(f"<div><b>{k}:</b> {html.escape(v)}</div>" for k, v in lines)
    return {
        "content-type": _FORWARDED,
        "text": text + "\n",
        "html": (
            '<div style="margin:16px 0 8px;color:#5f6368">'
            f"<div>---------- Forwarded message ----------</div>{rows}</div>"
        ),
    }


def _is_attachment(part: dict[str, Any]) -> bool:
    return str(part.get("content-disposition") or "").lower() == "attachment"


def _is_file(part: dict[str, Any]) -> bool:
    """A part the reader lists as a file (mime.list_attachments' rule): an
    attachment, or inline with a file name. A Content-Type name= alone is not:
    some programs name the body itself."""
    disposition = str(part.get("content-disposition") or "").lower()
    return disposition == "attachment" or (disposition == "inline" and bool(part.get("filename")))


def _single_part(body: list[Any]) -> bool:
    """A message whose body is one part, not a multipart."""
    return (
        len(body) == 1
        and isinstance(body[0], dict)
        and not str(body[0].get("content-type", "")).lower().startswith("multipart/")
    )


def _snippet_text(parts: list[Any]) -> str:
    """The first words of a message, as the reader shows it: of a body in two forms
    from the HTML one, as the plain one is often a poor copy of it, with long
    links and rows of signs. Without what it quotes, unless there is nothing else."""
    # (HTML, plain) texts: of one alternative, or one part that has none.
    bodies: list[tuple[list[str], list[str]]] = []
    left = QUOTABLE_TEXT * 4
    single = _single_part(parts)
    last: Any = None
    for p, alternative in _body_parts(parts):
        ctype, content = p.get("content-type", ""), p.get("content")
        if ctype not in ("text/plain", "text/html") or not isinstance(content, str):
            continue
        # Files stay out, also an "inline" text file (Apple Mail), whose start
        # would otherwise show as the message's snippet; a message that is one
        # named inline part keeps it as its text.
        if _is_attachment(p) or (_is_file(p) and not (single and p is parts[0])):
            continue
        if alternative is None or alternative is not last:
            bodies.append(([], []))
        last = alternative
        if ctype == "text/html":
            bodies[-1][0].append(content[:left])
            left = max(0, left - len(content))
        else:
            bodies[-1][1].append(content[:SNIPPET_SOURCE])

    for quotes in (False, True):
        text = " ".join(
            _first_of(
                [html_to_text(h, quotes, SNIPPET_SOURCE, SNIPPET_TAGS) for h in htmls], quotes
            )
            or _first_of(plains, quotes)
            for htmls, plains in bodies
        )
        if text.strip():
            break
    return re.sub(r"\s+", " ", text).strip()


def _first_of(texts: list[str], quotes: bool) -> str:
    """The lines of these texts, without quoted ones (">") unless ``quotes``."""
    lines = [ln for text in texts for ln in text.splitlines()]
    return "\n".join(ln for ln in lines if quotes or not ln.lstrip().startswith(">")).strip()


def message_id_from_file(path: str) -> str | None:
    try:
        with open(path, "rb") as f:
            for _ in range(300):
                line = f.readline()
                if not line or line in (b"\r\n", b"\n"):
                    break
                if line[:11].lower() == b"message-id:":
                    m = re.search(rb"<([^>\r\n]+)>", line)
                    if m:
                        return m.group(1).decode("utf-8", errors="replace")
    except OSError:
        return None
    return None


__all__ = ["ROLE_TAGS", "AccountService", "escape_phrase", "local_folder"]
