"""What happens when you archive, delete, star or label a message.

Every action changes tags at once, so the UI is right immediately, and is
then carried to the server:

* Read, starred and replied state travel as Maildir flags: notmuch renames
  the files (``synchronize_flags``) and mbsync pushes the flags. A flag change
  cannot lose mail.
* Everything that moves or deletes mail is done **on the server first**, by
  :class:`metomail.imap.WriteClient`, and mbsync then mirrors the result. A
  move is one server operation, so the server never drops the original before
  the copy exists — which a local file move pushed by mbsync could not
  guarantee when the server refused the upload (quota, size limits).

Server operations are queued in the store and applied by the account's sync
worker before each mbsync run, in order, so an undo queued after an archive
simply moves the message back. Imported messages wait behind them, and go up
once that run has shown what the server has. A local archive has no server: the same queue
is applied to its Maildir by :class:`metomail.localstore.LocalClient`.

**Which copy.** Several local files can share a Message-ID: mail you sent
yourself is in INBOX and Sent, and a sender can reuse the Message-ID of a
message you already keep. notmuch merges them into one message, so every
action resolves, per message, which folder's copy it means: the folder of the
view it was taken in; otherwise the inbox copy; otherwise the only copy
outside Sent and Drafts. When that is still ambiguous the message is left
alone and reported, rather than guessed at.
"""

from __future__ import annotations

import imaplib
import json
import logging
import os
import re
import ssl
import time
import uuid
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from metomail import outbox
from metomail.accounts import Account
from metomail.imap import ImapError, Outcome, WriteClient
from metomail.localstore import LocalClient, as_shown
from metomail.maildir import role_folder
from metomail.mbsync import far_uid, local_folder, nested_under_inbox, server_folder
from metomail.notmuch import (
    Notmuch,
    NotmuchError,
    can_name,
    id_query,
    ids_query,
    validate_tag,
)
from metomail.oauth import OAuthError
from metomail.store import Store

if TYPE_CHECKING:
    from metomail.importer import Here
    from metomail.service import AccountService

log = logging.getLogger("metomail.actions")

CHUNK = 200
MAX_ATTEMPTS = 5

ACTIONS = (
    "archive",
    "inbox",
    "trash",
    "spam",
    "not_spam",
    "delete_forever",
    "read",
    "unread",
    "star",
    "unstar",
    "move",
)
FLAG_ACTIONS = ("read", "unread", "star", "unstar")
# Folder roles an action never takes a copy from unless taken in that view.
PROTECTED_ROLES = ("sent", "drafts")
FALLBACK_NAMES = {
    "archive": "Archive",
    "trash": "Trash",
    "spam": "Junk",
    "sent": "Sent",
    "drafts": "Drafts",
}


class ActionError(ValueError):
    pass


def _chunks(items: list[str], size: int = CHUNK) -> Iterable[list[str]]:
    for i in range(0, len(items), size):
        yield items[i : i + size]


class Result:
    def __init__(self) -> None:
        self.done = 0
        self.skipped = 0  # the copy to act on was ambiguous
        self.unnamed = 0  # no query can name them (see can_name)
        # Local folder each moved message was taken from, for an exact undo.
        self.origins: dict[str, list[str]] = {}


class Actions:
    def __init__(self, svc: AccountService):
        self.svc = svc
        # Message ids the caller named one by one (Undo sends exactly the ones
        # an action moved), as opposed to ids expanded from a conversation.
        self._named: set[str] = set()

    @property
    def account(self) -> Account:
        return self.svc.account

    @property
    def nm(self) -> Notmuch:
        return self.svc.nm

    # --- entry points ----------------------------------------------------------

    def apply(
        self,
        action: str,
        message_ids: list[str],
        folder: str | None = None,
        source: str | None = None,
        named: Iterable[str] = (),
    ) -> Result:
        """Apply an action. ``source`` is the view it was taken in ("inbox",
        "archive", "sent", "drafts", "spam", "trash" or "folder:<name>").
        ``named`` are the ids the caller listed itself, not from a thread."""
        self._named = set(named)
        if action not in ACTIONS:
            raise ActionError(f"Unknown action {action!r}")
        source_folder = self._source_folder(source)
        if action == "move":
            if self.account.topology == "allmail":
                raise ActionError("Gmail accounts use labels, not folders")
            if not folder or folder not in self.svc.folder_names():
                raise ActionError("Unknown folder")
        result = Result()
        handler = getattr(self, f"_do_{action}")
        result.unnamed = len({m for m in (*message_ids, *self._named) if not can_name(m)})
        for chunk in _chunks([m for m in message_ids if can_name(m)]):
            handler(chunk, source_folder, folder, result)
        if result.done:
            self.svc.kick()
        return result

    def labels(self, message_ids: list[str], add: list[str], remove: list[str]) -> int:
        """Returns how many messages that was done for."""
        add = [validate_tag(t) for t in add]
        remove = [validate_tag(t) for t in remove]
        reserved = {"inbox", "sent", "draft", "deleted", "spam", "archive", "new"}
        if reserved & (set(add) | set(remove)):
            raise ActionError("Use the archive, trash and spam actions for system folders")
        nameable = [m for m in message_ids if can_name(m)]
        for chunk in _chunks(nameable):
            self.nm.tag(ids_query(chunk), add=add, remove=remove)
            if self.account.topology == "allmail" and self.account.gmail_labels:
                self._queue("gmail_labels", chunk, add=add, remove=remove)
        self.svc.kick()
        return len(nameable)

    def queue_append(self, role: str, raw: bytes, flags: str = "(\\Seen)") -> None:
        """Store a copy of a message on the server (e.g. in Sent), spooled to
        disk first so it survives a restart and an unreachable server."""
        dest, record = self._destination(role)
        self.queue_file(dest, raw, flags, record_role=record)
        self.svc.kick()

    def queue_file(
        self,
        dest: str,
        raw: bytes,
        flags: str = "(\\Seen)",
        record_role: str | None = None,
    ) -> None:
        """Queue filing ``raw`` in the local folder ``dest`` (created on the
        server when missing). The caller kicks the sync worker."""
        payload = self.spool(dest, raw, flags, record_role)
        self.svc.store.enqueue_op(self.account.id, "append", payload)

    def spool(
        self,
        dest: str,
        raw: bytes,
        flags: str,
        record_role: str | None = None,
        date: float | None = None,
        imported: tuple[str, str] | None = None,
        again: bool = False,
    ) -> dict[str, Any]:
        """Write a message to file on the server to disk, and return the queued
        change for it. ``date`` is the arrival time to keep; ``imported`` an
        import's record of it (digest, source folder), forgotten if the server
        never takes the message, so importing again tries again; ``again``
        that it is to go there although the account has the same mail."""
        spool = self.svc.accounts.dir(self.account.id) / "outbox"
        spool.mkdir(parents=True, exist_ok=True)
        name = f"{uuid.uuid4().hex}.eml"
        # Whole or not at all: a full disk left a partial file with no queued
        # change to file it (robustness audit).
        tmp = spool / f".{name}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(raw)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, spool / name)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        payload: dict[str, Any] = {
            "ids": [],
            "file": name,
            "dest": self._server(dest),
            "flags": flags,
            "record_role": record_role,
        }
        if date:
            payload["date"] = date
        if imported:
            payload["imported"] = list(imported)
            payload["again"] = again
        return payload

    # --- folders and copies ----------------------------------------------------

    def _folder(self, role: str) -> str | None:
        return role_folder(self.account, role)

    def _inbox(self) -> str:
        return self._folder("inbox") or "INBOX"

    def _server(self, local: str) -> str:
        return server_folder(self.account, local)

    def _source_folder(self, source: str | None) -> str | None:
        """The local folder a view stands for, or None for searches and labels."""
        if not source:
            return None
        if source.startswith("folder:"):
            name = source[len("folder:") :]
            if name not in self.svc.folder_names():
                raise ActionError("Unknown folder")
            return name
        if source == "inbox":
            return self._inbox()
        if source in ("archive", "spam", "trash"):
            # A server without the role's folder gets a fallback on the first
            # move there, recorded as the role only once applied: an Undo
            # before that found no source and did nothing (review, round 4).
            found = self._folder(source)
            if found is None and self.account.topology != "allmail":
                found = self._destination(source)[0]
            return found
        if source in ("sent", "drafts"):
            return self._folder(source)
        return None

    def _protected(self) -> set[str]:
        return {f for f in (self._folder(r) for r in PROTECTED_ROLES) if f}

    def _copies(self, ids: list[str]) -> dict[str, set[str]]:
        """Local folders holding a file of each message."""
        root = self.nm.mail_dir
        out: dict[str, set[str]] = {i: set() for i in ids}
        messages = self.nm.show(ids_query(ids), entire_thread=False, body=False, include_html=False)
        for m in messages:
            files = m.get("filename") or []
            for f in files if isinstance(files, list) else [files]:
                try:
                    rel = Path(f).relative_to(root)
                except ValueError:
                    continue
                if len(rel.parts) >= 3:
                    out.setdefault(m["id"], set()).add("/".join(rel.parts[:-2]))
        return out

    def _pick(
        self, copies: set[str], source: str | None, exclude: set[str], result: Result
    ) -> str | None:
        """The one copy an action means, or None (counted when ambiguous)."""
        if source is not None:
            return source if source in copies and source not in exclude else None
        candidates = copies - self._protected() - exclude
        if self._inbox() in candidates:
            return self._inbox()
        if len(candidates) == 1:
            return next(iter(candidates))
        if len(candidates) > 1:
            result.skipped += 1
        return None

    def _destination(self, role: str) -> tuple[str, str | None]:
        """(local folder, role to record) for a role's folder, with a fallback
        name when the server has none. Servers that keep every folder under
        INBOX (Courier, many cPanel hosts) get the fallback there too."""
        existing = self._folder(role)
        if existing:
            return existing, None
        name = FALLBACK_NAMES[role]
        return (f"INBOX/{name}" if nested_under_inbox(self.account) else name), role

    def _move_copies(
        self,
        ids: list[str],
        source: str | None,
        dest: str,
        add: list[str],
        remove: list[str],
        result: Result,
        record_role: str | None = None,
    ) -> None:
        """Queue a server move of the chosen copy of each message to ``dest``."""
        groups: dict[str, list[str]] = {}
        for mid, copies in self._copies(ids).items():
            if source is not None and source not in copies and mid in self._named:
                # No file there yet: the move that takes it there may still be
                # queued, or applied with mbsync yet to follow. An undo right
                # after a trash found nothing and did nothing. As in _do_inbox,
                # the server decides: it moves the copy in ``source`` or reports
                # it absent. Only for ids named one by one (Undo names exactly
                # what was moved): widened for a whole conversation, it counted,
                # tagged and reported as moved messages that were never in the
                # view, and Undo then moved their older copies (review, round 4).
                copies = copies | {source}
            picked = self._pick(copies, source, {dest}, result)
            if picked:
                groups.setdefault(picked, []).append(mid)
        for from_folder, group in groups.items():
            self.nm.tag(ids_query(group), add=add, remove=remove)
            self._queue(
                "move",
                group,
                sources=[self._server(from_folder)],
                dest=self._server(dest),
                record_role=record_role,
            )
            result.done += len(group)
            result.origins.setdefault(from_folder, []).extend(group)

    # --- flag actions (Maildir flags; mbsync pushes them) ------------------------

    def _do_read(self, ids: list[str], _s: str | None, _f: Any, result: Result) -> None:
        self.nm.tag(ids_query(ids), remove=["unread"])
        result.done += len(ids)

    def _do_unread(self, ids: list[str], _s: str | None, _f: Any, result: Result) -> None:
        self.nm.tag(ids_query(ids), add=["unread"])
        result.done += len(ids)

    def _do_star(self, ids: list[str], _s: str | None, _f: Any, result: Result) -> None:
        self.nm.tag(ids_query(ids), add=["flagged"])
        result.done += len(ids)

    def _do_unstar(self, ids: list[str], _s: str | None, _f: Any, result: Result) -> None:
        self.nm.tag(ids_query(ids), remove=["flagged"])
        result.done += len(ids)

    # --- folder actions -------------------------------------------------------------

    def _do_archive(self, ids: list[str], source: str | None, _f: Any, result: Result) -> None:
        inbox = self._inbox()
        # Archive means "out of the inbox", or out of the user folder being
        # viewed; from Sent, Trash, Spam, Archive or a search it means the inbox.
        role_folders = {self._folder(r) for r in ("trash", "spam", "archive")}
        if source is None or source in self._protected() or source in role_folders:
            source = inbox
        if self.account.topology == "allmail":
            # The Inbox is a label in Gmail; archiving removes it.
            group = self.nm.search_messages(
                f"({ids_query(ids)}) and tag:inbox", 0, len(ids) + 10, include_excluded=True
            )
            if group:
                self.nm.tag(ids_query(group), remove=["inbox"])
                self._queue("gmail_archive", group)
                result.done += len(group)
            return
        dest, record = self._destination("archive")
        self._move_copies(ids, source, dest, ["archive"], ["inbox"], result, record)

    def _do_trash(self, ids: list[str], source: str | None, _f: Any, result: Result) -> None:
        if self.account.topology == "allmail":
            self._gmail_move(ids, "trash", ["deleted"], ["inbox"], result)
            return
        dest, record = self._destination("trash")
        self._move_copies(ids, source, dest, ["deleted"], ["inbox", "archive"], result, record)

    def _do_spam(self, ids: list[str], source: str | None, _f: Any, result: Result) -> None:
        if self.account.topology == "allmail":
            self._gmail_move(ids, "spam", ["spam"], ["inbox"], result)
            return
        dest, record = self._destination("spam")
        self._move_copies(ids, source, dest, ["spam"], ["inbox", "archive"], result, record)

    def _do_inbox(self, ids: list[str], source: str | None, _f: Any, result: Result) -> None:
        """Back to the inbox: from the viewed folder, or else from Archive,
        Trash and Spam. Not narrowed by where the files are now, because the
        action it undoes may still be queued; the server decides."""
        self.nm.tag(ids_query(ids), add=["inbox"], remove=["archive", "deleted", "spam"])
        roles = self.account.roles
        if self.account.topology == "allmail":
            # Out of Trash or Spam if it is there, else just the Inbox label.
            if source and source in {self._folder("trash"), self._folder("spam")}:
                sources = [self._server(source)]
            else:
                sources = [roles.get("trash", ""), roles.get("spam", "")]
            self._queue("gmail_restore", ids, sources=[s for s in sources if s])
        else:
            if source is not None and source != self._inbox():
                sources = [self._server(source)]
            else:
                # The roles' folders, or the fallbacks a still-queued move
                # will create.
                sources = [
                    self._server(self._destination(r)[0]) for r in ("archive", "trash", "spam")
                ]
            self._queue("move", ids, sources=sources, dest=self._server(self._inbox()))
        result.done += len(ids)

    def _do_not_spam(self, ids: list[str], source: str | None, f: Any, result: Result) -> None:
        self._do_inbox(ids, self._folder("spam") or source, f, result)

    def _do_delete_forever(self, ids: list[str], _s: str | None, _f: Any, result: Result) -> None:
        trash = self.account.roles.get("trash")
        if not trash:
            raise ActionError("This account has no Trash folder")
        shown: dict[str, str | None] = {}
        if self.account.local:
            coming: dict[str, set[str]] = {}
            for op in self.svc.store.pending_ops(self.account.id, 10**6, imports=False):
                if op["op"] == "move" and op["payload"]["dest"] == self._server(trash):
                    for m in op["payload"]["ids"]:
                        coming.setdefault(m, set()).update(op["payload"]["sources"])
            shown = as_shown(self.nm, ids, trash, coming)
            ids = [m for m in ids if shown.get(m, "") is not None]
            result.skipped += sum(content is None for content in shown.values())
        if ids:
            seen = {m: content for m, content in shown.items() if content}
            self._queue("delete", ids, sources=[trash], **({"shown": seen} if seen else {}))
        result.done += len(ids)

    def _do_move(self, ids: list[str], source: str | None, folder: str, result: Result) -> None:
        role_by_folder = {role_folder(self.account, r): r for r in self.account.roles}
        tag_for = {"inbox": "inbox", "trash": "deleted", "spam": "spam", "archive": "archive"}
        role = role_by_folder.get(folder)
        add = [tag_for[role]] if role in tag_for else []
        remove = [t for t in ("inbox", "archive", "deleted", "spam") if t not in add]
        self._move_copies(ids, source, folder, add, remove, result)

    def _gmail_move(
        self, ids: list[str], role: str, add: list[str], remove: list[str], result: Result
    ) -> None:
        dest = self.account.roles.get(role)
        if not dest:
            raise ActionError(f"This Gmail account has no {role} folder")
        self.nm.tag(ids_query(ids), add=add, remove=remove)
        roles = self.account.roles
        sources = [roles.get("all", "")] + [
            roles.get(r, "") for r in ("trash", "spam") if r != role
        ]
        self._queue("gmail_move", ids, sources=[s for s in sources if s], dest=dest)
        result.done += len(ids)

    # --- the queue ---------------------------------------------------------------

    def _queue(self, op: str, ids: list[str], **payload: Any) -> None:
        self.svc.store.enqueue_op(self.account.id, op, {"ids": ids, **payload})


# --- applying the queue ------------------------------------------------------------


# How long one run uploads imported messages before it lets mbsync fetch new
# mail; the worker then goes on with the next run at once (sync.py).
IMPORT_SECONDS = 120.0
# An imported message that failed waits this long for its next attempt, however
# often the user's own changes wake the worker: a server that is out of order
# for a while must not make a whole import give up.
RETRY_SECONDS = 300.0
# So many commands in a row that the server refused so badly that the
# connection was dropped: logging in for every message would look like an attack.
MAX_RECONNECTS = 3
# Replies that refuse everything for now: not this message's fault. The import
# waits, for good if need be (a full mailbox), and the web UI says why.
_NOT_NOW = re.compile(
    r"throttl|too many|try again|\[(UNAVAILABLE|INUSE|SERVERBUG|CONTACTADMIN|OVERQUOTA)\]"
    r"|quota|mailbox (is )?full|disk (is )?full|no space",
    re.I,
)


def _due(
    svc: AccountService,
    stop: Callable[[], bool],
    more: Callable[[], None],
    imports: bool = True,
    after: int | None = None,
) -> Iterator[dict[str, Any]]:
    """Queued changes, each offered once per run (one that fails waits for a
    later sync): the user's own, in order, then imported messages waiting for
    upload, for IMPORT_SECONDS; ``more`` is called when that was not enough.

    With ``after``, the imported ones only, and until the user makes another
    change (one queued after that one): an import of a large backup takes
    hours, and an archived message must not wait for it. The next sync carries
    it out. Here, after mbsync ran, it could overtake an older change that
    failed (an undo what it undoes), or miss a message that only its UID finds."""
    store, account_id = svc.store, svc.account.id
    own, uploaded = 0, False
    # Trying a message sets its time, so none is offered twice in one run.
    before = time.time() - RETRY_SECONDS
    deadline = time.monotonic() + IMPORT_SECONDS
    while not stop():
        if after is None:
            ops = store.pending_ops(account_id, after=own, imports=False)
            for op in ops:
                if stop():
                    return
                yield op
                own = op["id"]
            if ops:
                continue
            if not imports:
                return
        elif uploaded and store.pending_ops(account_id, 1, after=after, imports=False):
            # At least one goes up a sync, however busy the user is.
            more()
            return
        op_ = store.next_import(account_id, before)
        if op_ is None:
            return
        if time.monotonic() >= deadline:
            more()
            return
        store.start_op(op_["id"])
        yield op_
        uploaded = True


def run_pending(
    svc: AccountService,
    stop: Callable[[], bool] = lambda: False,
    more: Callable[[], None] = lambda: None,
    imports: bool = True,
    after: int | None = None,
    own_name: Callable[[str], str] | None = None,
    on_applied: Callable[[int], None] = lambda n: None,
) -> tuple[int, int]:
    """Apply queued server operations (see ``_due`` for the order). Called by
    the sync worker before mbsync runs, without ``imports``, and again for
    those alone once it has, until there is a change ``after`` the last one
    that the first run knew. ``stop`` ends the run between two changes, and
    ``more`` is called when the next sync should follow at once: something is
    left that nothing is wrong with. Returns (applied, failed).

    Network and login failures stop the batch without counting as attempts:
    an outage must not make queued changes give up. Other failures are retried
    on later syncs and dropped, with a log line, after MAX_ATTEMPTS.

    A local archive's changes are applied to its Maildir instead
    (:class:`metomail.localstore.LocalClient`); there is nothing to sign in to.
    ``own_name`` gives the folder for a name that 1.5.0 may have queued
    (:class:`metomail.localstore.Spelling`). ``on_applied`` hears how many are
    done after each.
    """
    store, account = svc.store, svc.account
    if not store.count_pending_ops(account.id, imports=None if imports else False):
        return 0, 0
    applied = failed = reconnects = 0
    # The imported message the server would not take "now", until the next one
    # shows whether that is about all of them.
    paused: tuple[dict[str, Any], str] | None = None
    moved: set[str] = set()  # by UID, which is out of date until mbsync ran
    kinds: Counter[str] = Counter()
    client: WriteClient | LocalClient | None = None
    if account.local:
        client = LocalClient(svc.nm, svc.moved_beside)
    uploads = _Uploads(svc)
    try:
        for op in _due(svc, stop, more, imports, after):
            if client is None:
                try:
                    credential = svc.credential()
                except (OAuthError, OSError) as exc:
                    # No token (revoked grant, Google unreachable) or no password
                    # file (mid-switch): like a failed login, not the op's fault.
                    log.warning("%s: cannot sign in, keeping queued changes: %s", account.id, exc)
                    break
            if own_name:
                op["payload"] = _with_names(op["payload"], own_name)
            importing = op["op"] == "import"
            if moved.intersection(op["payload"].get("ids", [])):
                more()
                break
            signed_in = client is not None
            try:
                if client is None:
                    client = WriteClient(account.server, credential, account.roles.get("all"))
                    signed_in = True
                if not _apply(client, svc, op, uploads):
                    store.restart_op(op["id"])
                    break
                store.finish_op(op["id"])
                applied += 1
                on_applied(applied)
                reconnects = 0
                moved.update(m for m in op["payload"].get("ids", []) if client.uids.get(m))
                if importing:
                    if paused:  # so it was about that one
                        failed += 1
                        _fail(store, svc, *paused)
                        paused = None
                    elif kinds["import"] == 0:
                        store.clear_import_errors(account.id)
                kinds[op["op"]] += 1
            except (ImapError, imaplib.IMAP4.error, OSError, ValueError, KeyError) as exc:
                broken = isinstance(exc, NETWORK_ERRORS) or (
                    isinstance(exc, ImapError) and exc.kind in ("auth", "limit", "network", "tls")
                )
                if broken:
                    log.warning("%s: connection lost, keeping queued changes: %s", account.id, exc)
                    # It is not the change's fault, and the rest would hit the
                    # same wall. Unless it is: a gateway that hangs up on one
                    # imported message, or an uplink too slow for its size,
                    # would stop the import there for good.
                    if importing and signed_in:
                        failed += 1
                        _fail(store, svc, op, f"The connection broke while uploading it: {exc}")
                    break
                if importing and not account.local and _NOT_NOW.search(str(exc)):
                    log.warning("%s: the server takes no imports now: %s", account.id, exc)
                    store.note_op(op["id"], str(exc))
                    if paused:
                        break
                    paused = op, str(exc)
                    continue
                failed += 1
                _fail(store, svc, op, str(exc))
                if isinstance(exc, imaplib.IMAP4.error) and not account.local:
                    # A refused command imaplib reports itself. Start the next
                    # change on a fresh connection.
                    if client is not None:
                        client.close()
                        client = None
                    reconnects += 1
                    if reconnects >= MAX_RECONNECTS and importing:
                        break
    finally:
        if client is not None:
            client.close()
    if applied or failed:
        # Which kinds went through, never what they touched: the evidence that
        # a path (Gmail's especially) works against the real server.
        done = ", ".join(f"{k} {n}" for k, n in sorted(kinds.items()))
        log.info(
            "%s: applied %d queued changes%s, %d failed",
            account.id,
            applied,
            f" ({done})" if done else "",
            failed,
        )
    return applied, failed


def _with_names(payload: dict[str, Any], own_name: Callable[[str], str]) -> dict[str, Any]:
    payload = dict(payload)
    if payload.get("sources"):
        payload["sources"] = [own_name(f) for f in payload["sources"]]
    if payload.get("dest"):
        payload["dest"] = own_name(payload["dest"])
    return payload


# Failures of the connection rather than of a change. imaplib.IMAP4.abort is a
# subclass of IMAP4.error.
NETWORK_ERRORS = (TimeoutError, ConnectionError, ssl.SSLError, imaplib.IMAP4.abort)


def _fail(store: Store, svc: AccountService, op: dict[str, Any], error: str) -> None:
    account = svc.account
    if op["attempts"] + 1 < MAX_ATTEMPTS:
        store.fail_op(op["id"], error)
        return
    log.error("Dropping %s for %s after %d attempts: %s", op["op"], account.id, MAX_ATTEMPTS, error)
    if op["op"] in ("append", "import"):
        # Never delete a message the server would not file (a Sent copy, an
        # imported message).
        directory = svc.accounts.dir(account.id) / "outbox"
        path = directory / Path(op["payload"].get("file") or "-").name
        if path.is_file():
            kept = outbox.keep(path, op["payload"], account, directory / "failed")
            log.error("%s: kept the unfiled message in %s", account.id, kept)
        if op["payload"].get("imported"):
            # Not imported, then: a later import of the same source tries again.
            store.forget_imported(account.id, *op["payload"]["imported"])
    store.finish_op(op["id"])


_NEAR_UID = re.compile(r",U=(\d+)")


def uid_locations(svc: AccountService, message_id: str) -> dict[str, tuple[int, int] | None] | None:
    """Where a message is on the server by UID, when its Message-ID cannot find it
    there; None when it can (the usual case).

    A message without a Message-ID, with one notmuch normalised (spaces
    removed), or with raw 8-bit bytes (the IMAP search is ASCII) was archived
    locally and quietly moved back by the next sync (robustness audit).
    """
    from metomail.service import message_id_from_file

    try:
        files = svc.nm.search_files(id_query(message_id))
    except (NotmuchError, ValueError):
        return None  # the usual Message-ID search then decides
    if not files:
        return None
    header = message_id_from_file(files[0])
    if header is not None and header.strip("<>") == message_id and message_id.isascii():
        return None
    mail_dir = svc.nm.mail_dir
    known: dict[str, tuple[int, int] | None] = {}
    for name in files:
        path = Path(name)
        m = _NEAR_UID.search(path.name)
        try:
            local = path.parent.parent.relative_to(mail_dir).as_posix()
        except ValueError:
            continue
        where = far_uid(mail_dir / local, int(m.group(1))) if m else None
        if where is None:
            continue
        folder = server_folder(svc.account, local)
        # Two copies in one folder: which one is meant cannot be known.
        known[folder] = None if folder in known else where
    return known


class _Uploads:
    """What a run has to know about the messages it stores on the server."""

    def __init__(self, svc: AccountService):
        self.svc = svc
        self.server = self._server(svc.account)  # the one this run writes to
        self._here: Here | None = None  # remembers the files it read
        self._tried: set[tuple[str, str]] | None = None  # before this run

    @staticmethod
    def _server(account: Account) -> tuple[str, str] | None:
        return (account.imap.host, account.imap.username) if account.imap else None

    def elsewhere(self) -> bool:
        """Whether the account has another mail server by now, or is gone."""
        now = self.svc.accounts.get(self.svc.account.id)
        return now is None or self._server(now) != self.server

    def has_come(self, raw: bytes, p: dict[str, Any]) -> bool:
        """Whether an imported message that waits for upload is here meanwhile.

        Not when the same mail went up before (two deliveries of a list mail, a
        message in two folders), or may have: a connection can break before the
        server's answer. What is here is that one then, and this one is to come
        beside it. 1.5.0 did not note which ones those are."""
        from metomail.importer import Here, content_of

        svc, account = self.svc, self.svc.account.id
        if p.get("again") or not p.get("imported"):
            return False
        twins = svc.store.imported_beside(account, p["imported"], content_of(raw))
        if twins:
            if self._tried is None:
                self._tried = svc.store.imports_tried(account)
            if "again" not in p or any(up or as_ in self._tried for as_, up in twins.items()):
                return False
        self._here = self._here or Here(svc)
        try:
            folder = local_folder(svc.account, p["dest"])
            return self._here.has(raw, folder, p.get("unproven", ()))
        except NotmuchError as exc:
            # Rather twice than not at all; its own folder is still asked.
            log.warning("%s: cannot check for mail that came meanwhile: %s", svc.account.id, exc)
            return False


def _apply(
    client: WriteClient | LocalClient, svc: AccountService, op: dict[str, Any], uploads: _Uploads
) -> bool:
    """Carry out one change. False if it has to be done again at the mail server
    that the account got meanwhile."""
    kind, p = op["op"], op["payload"]
    account = svc.account
    for mid in [] if account.local else p.get("ids", []):
        if mid not in client.uids:
            locations = uid_locations(svc, mid)
            if locations is not None:
                client.uids[mid] = locations
    outcomes: list[str] = []
    if kind in ("move", "gmail_move", "append", "import") and p.get("dest"):
        client.ensure(p["dest"])
    if kind in ("move", "gmail_move"):
        if account.local:
            svc.moved.update(p["ids"])
        outcomes = [client.move(p["sources"], mid, p["dest"]) for mid in p["ids"]]
    elif kind == "gmail_restore":
        outcomes = [client.gmail_restore(p["sources"], mid) for mid in p["ids"]]
    elif kind == "gmail_archive":
        outcomes = [client.gmail_labels(mid, [], ["\\Inbox"]) for mid in p["ids"]]
    elif kind == "gmail_labels":
        outcomes = [
            client.gmail_labels(mid, p.get("add", []), p.get("remove", [])) for mid in p["ids"]
        ]
    elif kind == "delete":
        if isinstance(client, LocalClient):
            shown = p.get("shown", {})
            if shown:
                svc.list_anew_later(shown)
            outcomes = [client.delete(p["sources"], mid, shown.get(mid)) for mid in p["ids"]]
        else:
            outcomes = [client.delete(p["sources"], mid) for mid in p["ids"]]
    elif kind in ("append", "import"):
        directory = svc.accounts.dir(account.id) / "outbox"
        path = directory / p["file"]
        if path.exists():
            raw = path.read_bytes()
            # Whether the account had it was asked when it was imported. Since
            # then it may have come from the server, in this folder or another.
            come = kind == "import" and uploads.has_come(raw, p)
            if not come:
                # Different mail can share a Message-ID, and here it would be lost.
                unless: Literal["message-id", "same"] = "same" if kind == "import" else "message-id"
                client.append(p["dest"], raw, p.get("flags", "(\\Seen)"), p.get("date"), unless)
            if uploads.elsewhere():
                log.info("%s: another mail server now; filing a message there", account.id)
                return False
            path.unlink(missing_ok=True)
            outbox.filed(directory, p, account)
            # What came may be this very one, its upload's answer lost.
            if p.get("imported") and (not come or op.get("tried")):
                digest, folder = p["imported"]
                svc.store.mark_uploaded(
                    account.id, digest, folder, local_folder(account, p["dest"])
                )
        elif p.get("imported"):
            # Never uploaded, then: a later import of the same source tries again.
            from metomail.importer import not_whole

            log.error("%s: the file of an imported message is gone", account.id)
            svc.store.forget_imported(account.id, *p["imported"])
            not_whole(svc, "A message waiting for upload lost its file. Import the source again.")
    else:
        log.error("Unknown queued operation %r for %s; dropping it", kind, account.id)
        return True
    role = p.get("record_role")
    if role and not account.roles.get(role):
        # A fallback folder now exists on the server: it is that role's folder
        # from here on, so restoring from it and its tags work.
        account.roles[role] = p["dest"]
        svc.accounts.record_role(account.id, role, p["dest"])
    left = sorted({o for o in outcomes if o != Outcome.DONE})
    if left:
        count = sum(1 for o in outcomes if o != Outcome.DONE)
        log.info("%s: %s left %d message(s) alone %s", account.id, kind, count, json.dumps(left))
    return True
