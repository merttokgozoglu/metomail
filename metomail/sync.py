"""Keeping each account's Maildir in step with its server.

One worker thread per account. A worker sleeps until its interval elapses or
something wakes it (a user action, the Sync button, a new account), then runs
one sync:

1. regenerate the mbsync and notmuch configs from the account record;
2. apply queued changes on the server (moves, deletions, Gmail labels, Sent
   copies), through IMAP, before mbsync sees anything;
3. bring the lists of large folders up to date (lists.py), so that mbsync
   need not wait for them, and run mbsync, adapting its pipeline depth to the
   server's rate limits (AIMD): once if all goes well, again after a failure
   that still brought mail or while imported messages wait for upload, and
   during a first download until nothing is left, indexing new mail as it lands
   so that it is usable before it finishes;
4. index, and bring folder-derived tags in line with the files (skipped
   while changes are still queued, so it cannot undo them);
5. for Gmail, import label changes;
6. upload imported messages for a while, now that what the server has is
   known here; the next sync follows at once and brings them down.

A local archive has no server: its worker indexes, applies queued changes to
the Maildir itself, indexes again and reconciles tags.
"""

from __future__ import annotations

import contextlib
import functools
import imaplib
import json
import logging
import socket
import subprocess
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from metomail import lists, mbsync, mbsync_journal, mbsync_state, progress, relay
from metomail.actions import run_pending
from metomail.gmail import begin_first_download, retire_inbox_mirror
from metomail.imap import SEARCH_TIMEOUT, ImapError, connect, folder_prefix, socket_timeout
from metomail.localstore import (
    FilesBusy,
    Spelling,
    own_files,
    show_what_opens,
    spell_out_names,
)
from metomail.maildir import ensure_database, reconcile, write_notmuch_config
from metomail.mbsync import DOWNLOADING, OVER, OVER_141
from metomail.notmuch import NotmuchError, can_name, id_query
from metomail.oauth import OAuthError

if TYPE_CHECKING:
    from metomail.service import AccountService

log = logging.getLogger("metomail.sync")


class AdaptiveRate:
    """Additive-increase / multiplicative-decrease control of mbsync's
    PipelineDepth, remembered across restarts."""

    MIN_DEPTH, MAX_DEPTH, INITIAL_DEPTH, STEP = 1, 50, 10, 2
    INITIAL_BACKOFF, MAX_BACKOFF = 30, 300

    def __init__(self, path: Path):
        self.path = path
        self.depth = self.INITIAL_DEPTH
        self.backoff = self.INITIAL_BACKOFF
        self.rate_limits = 0
        try:
            data = json.loads(path.read_text())
            self.depth = int(data.get("depth", self.depth))
            self.rate_limits = int(data.get("rate_limits", 0))
        except (OSError, ValueError):
            pass
        self.depth = max(self.MIN_DEPTH, min(self.MAX_DEPTH, self.depth))

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps({"depth": self.depth, "rate_limits": self.rate_limits}))
        except OSError as exc:
            log.warning("Cannot save rate state: %s", exc)

    def success(self) -> None:
        self.depth = min(self.MAX_DEPTH, self.depth + self.STEP)
        self.backoff = self.INITIAL_BACKOFF
        self._save()

    def limited(self) -> None:
        self.depth = max(self.MIN_DEPTH, self.depth // 2)
        self.backoff = min(self.MAX_BACKOFF, self.backoff * 2)
        self.rate_limits += 1
        self._save()


@dataclass
class SyncStatus:
    state: str = "idle"  # idle | syncing | error
    # pending | mbsync | indexing | labels | uploading | rate-limited | waiting
    phase: str = ""
    folder: str = ""
    pulled: int = 0
    remote_total: int = 0
    started_at: float = 0.0
    finished_at: float = 0.0
    last_success: float = 0.0
    error: str = ""
    error_kind: str = ""
    rate_limited: bool = False
    pending: int = 0
    resume_at: float = 0.0  # when a wait that the server asked for ends
    # Folders that mbsync refuses, when each last synced (0: never), and whether
    # that is because it was made again on the server.
    behind: list[dict[str, Any]] = field(default_factory=list)
    progress: progress.Progress = field(default_factory=progress.Progress)
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        elapsed = (self.finished_at or time.time()) - self.started_at if self.started_at else 0
        return {
            "state": self.state,
            "phase": self.phase,
            "folder": self.folder,
            "pulled": self.pulled,
            "remote_total": self.remote_total,
            "elapsed_seconds": round(elapsed, 1),
            "last_success": self.last_success,
            "error": self.error,
            "error_kind": self.error_kind,
            "rate_limited": self.rate_limited,
            "pending": self.pending,
            "resumes_in": max(0, round(self.resume_at - time.time())),
            "behind": self.behind,
            **self.progress.snapshot(),
        }


class _PassCount:
    """New mail in one mbsync pass, counted two ways; the status shows the larger.

    One is what the index has taken in so far, the other mbsync's own count,
    which through a pipe comes only in its summary at the very end.
    """

    def __init__(self, status: SyncStatus):
        self._status = status
        self._before = status.pulled
        self._indexed = 0
        self._reported = 0
        self._lock = threading.Lock()  # the indexer thread counts too

    def indexed(self, n: int) -> None:
        with self._lock:
            self._indexed += n
            self._show()

    def reported(self, n: int) -> None:
        # mbsync's own count, from its summary; keep the largest seen.
        with self._lock:
            self._reported = max(self._reported, n)
            self._show()

    def _show(self) -> None:
        self._status.pulled = self._before + max(self._indexed, self._reported)


class AuthFailed(Exception):
    pass


class SyncFailed(Exception):
    pass


class ConfigUnread(Exception):
    """mbsync could not open its config file: a matter of this computer, not of
    the mail server."""

    def __init__(self, why: str):
        # metomail wrote that file a moment ago, as the same user. If mbsync may
        # not read it, something forbids it to that program.
        super().__init__(
            "No mail is synced: mbsync is not allowed to read its config file. A security "
            "profile of the computer that metomail runs on forbids it; Ubuntu has such a "
            "profile (AppArmor) for /usr/bin/mbsync. What to do: see "
            '"mbsync may not read its config file" in docs/deployment.md.'
            if why == "Permission denied"
            else f"No mail is synced: mbsync cannot open its config file ({why})."
        )


class AccountWorker:
    MAX_RUN_SECONDS = 6 * 3600
    INDEX_EVERY = 30
    FAILED_SYNCS = 3  # syncs that pull nothing and fail, which end a first download
    GAVE_UP = 3  # times that the relay gave up in a row, after which it rests
    REST = 24 * 3600

    def __init__(
        self,
        svc: AccountService,
        interval: int,
        synced: Callable[[AccountService, bool], None] = lambda svc, whole: None,
    ):
        self.svc = svc
        self.interval = interval
        # Called after every sync, with whether the index has all mail now.
        self.synced = synced
        self.status = SyncStatus()
        self.lock = threading.Lock()  # held for the whole sync: owns the Maildir
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._downloading = False  # set at the start of each sync
        self._caught_up = False  # a pass of this sync found nothing to pull
        self._more = False  # queued changes are left for the next sync, at once
        # What mbsync could not sync: folders by name, or something else.
        self._broken: set[str] = set()
        self._elsewhere = False
        self._refused: set[str] = set()  # folders, in the last pass
        self._anew: set[str] = set()  # those of them made again on the server
        self._anew_logged: set[str] = set()
        self._left_alone: set[Path] = set()  # broken journals, already logged
        self._gave_up = 0  # times in a row that the relay did
        # Folders to sync without it, by server_id and name: until when.
        self._directly: dict[tuple[str, str], float] = {}
        self._asks: imaplib.IMAP4 | None = None  # the connection of _bring_lists
        self._thread: threading.Thread | None = None
        self._proc: subprocess.Popen[str] | None = None
        self.rate = AdaptiveRate(svc.accounts.dir(svc.account.id) / "rate.json")

    # --- lifecycle ---------------------------------------------------------------

    def start(self, run_now: bool = True) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._loop, name=f"sync-{self.svc.account.id}", daemon=True
        )
        self._thread.start()
        if run_now:
            self.kick()

    def end(self) -> None:
        """Ask the worker to stop and a running mbsync to end, without waiting."""
        self._stop.set()
        self._wake.set()
        proc = self._proc
        if proc is not None and proc.poll() is None:
            proc.terminate()
        asks = self._asks
        if asks is not None:
            # It may be waiting for an answer, for up to SEARCH_TIMEOUT. Not
            # SSLSocket's own shutdown(), which is for the thread that reads.
            with contextlib.suppress(OSError):
                socket.socket.shutdown(asks.sock, socket.SHUT_RDWR)

    def stop(self, timeout: float = 30) -> bool:
        """Stop the worker, killing a running mbsync. True once it has exited.

        mbsync must not outlive its account: if the Maildir disappears under a
        running mbsync while its sync state survives, the missing files look
        like deletions and are expunged on the server.
        """
        self.end()
        proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        if self._thread:
            self._thread.join(timeout=timeout)
            return not self._thread.is_alive()
        return True

    def kick(self) -> None:
        self._wake.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            timeout = self.interval if self.interval > 0 else None
            self._wake.wait(timeout=timeout)
            if self._stop.is_set():
                return
            self._wake.clear()
            if not self.svc.account.sync_enabled:
                continue
            try:
                self.sync()
            except Exception:  # keep the worker alive whatever happens
                log.exception("Sync of %s crashed", self.svc.account.id)

    # --- one sync ---------------------------------------------------------------

    def sync(self) -> None:
        with self.lock:
            st = self.status
            st.state, st.phase, st.error, st.error_kind = "syncing", "pending", "", ""
            st.started_at, st.finished_at, st.pulled = time.time(), 0.0, 0
            st.rate_limited = False
            account, accounts = self.svc.account, self.svc.accounts
            learn = settled = indexed = False
            try:
                write_notmuch_config(account, accounts)
                mail_dir = self.svc.nm.mail_dir
                new = not (mail_dir / ".notmuch").exists()
                if new and not account.local and mbsync.has_mail(mail_dir):
                    # The index is built anew from the files, which takes a while.
                    (mail_dir / DOWNLOADING).touch()
                ensure_database(self.svc.nm)
                if account.local:
                    self._sync_local()
                    indexed = True
                    st.state, st.last_success = "idle", time.time()
                    return
                # Server changes first (moves, deletions, Sent copies), then
                # mbsync mirrors the result. Changes queued while mbsync runs
                # wake the worker again and go out on the next pass.
                gmail = account.topology == "allmail"
                self._learn_prefix()
                if gmail:
                    begin_first_download(account, self.svc.nm.mail_dir)
                self._downloading = self._first_download_running()
                self._caught_up = False
                began = time.time()
                steps = [progress.SEND, progress.CHECK, progress.INDEX]
                if gmail and account.gmail_labels:
                    steps.append(progress.LABELS)
                pace = self.svc.store.get_json(f"pace:{account.id}", {})
                st.progress.begin(steps, pace, first=self._downloading)
                offered, self._more = self.svc.store.last_op(account.id), False
                self._apply_pending(imports=False)
                another = self._more  # change to a message that has moved just now
                sent = time.time()  # what went up until now comes down with this sync
                self._broken, self._elsewhere = set(), False
                st.progress.step(progress.CHECK)
                settled = self._mbsync_passes()
                self._end_download(settled)
                st.phase = "indexing"
                st.progress.step(progress.INDEX)
                self.svc.nm.new()
                if gmail and retire_inbox_mirror(account, self.svc.nm, settled):
                    self.svc.nm.new()
                indexed = True
                # Imported messages still to upload are not here yet: no reason
                # to put off bringing tags in line with the folders.
                pending_left = self.svc.store.count_pending_ops(account.id, imports=False)
                reconcile(self.svc.nm, account, full=pending_left == 0)
                if account.topology == "allmail" and account.gmail_labels:
                    st.phase = "labels"
                    st.progress.step(progress.LABELS)
                    self._gmail_labels()
                if st.error_kind != "partial":
                    st.error = ""
                if self.svc.account is account:  # and not meanwhile at another server
                    self._note_state(st.error, settled, began, sent)
                    if settled or self._caught_up:
                        self._note_behind(sent)
                    if self._caught_up and not another:
                        self._upload_imports(offered)
                # Asked again: an upload can take minutes.
                learn = (settled or self._caught_up) and self.svc.account is account
                st.state, st.last_success = "idle", time.time()
            except AuthFailed as exc:
                st.state, st.error, st.error_kind = "error", str(exc), "auth"
            except SyncFailed as exc:
                st.state, st.error, st.error_kind = "error", str(exc), "server"
                log.warning("Sync of %s stopped: %s", account.id, exc)
            except (ConfigUnread, NotmuchError, OSError) as exc:
                st.state, st.error, st.error_kind = "error", str(exc), "local"
                log.error("Sync of %s failed: %s", account.id, exc)
            except Exception as exc:  # never leave the status stuck on "syncing"
                st.state, st.error, st.error_kind = "error", f"Unexpected error: {exc}", "bug"
                log.exception("Sync of %s crashed", account.id)
            finally:
                self.synced(self.svc, indexed)
                st.phase, st.folder = "", ""
                if pace := st.progress.finish(learn, whole=settled):
                    self.svc.store.set_json(f"pace:{account.id}", pace)
                st.finished_at = time.time()
                st.pending = self.svc.store.count_pending_ops(account.id)
                self.svc.invalidate_counts()

    def _sync_local(self) -> None:
        """A local archive: its queued changes are made to the Maildir. Index
        first, so they find the files that arrived since the last run."""
        svc, st = self.svc, self.status
        nm, account, store = svc.nm, svc.account, svc.store
        began = time.monotonic()

        def give_up() -> bool:
            if time.monotonic() - began > 2:
                st.phase = "waiting"  # the web UI says what for
            return self._stop.is_set() or self.svc is not svc

        try:
            with own_files(svc.accounts.dir(account.id), give_up):
                st.phase = "indexing"
                # Until a sync finds no name from before 1.5.1, neither on disk
                # nor queued by a page that was still open.
                spelling, renamed = None, False
                if not store.get_meta(f"names:{account.id}"):
                    spelling = Spelling(nm.mail_dir, store.imported_folders(account.id))
                    renamed = spell_out_names(nm.mail_dir, spelling)
                    svc.invalidate_counts()
                nm.new()
                self._apply_pending(own_name=spelling.own if spelling else None)
                st.phase = "indexing"
                nm.new()
                svc.list_anew()
                moved, svc.moved = svc.moved, set()
                show_what_opens(nm, [id_query(m) for m in moved if can_name(m)])
                pending_left = store.count_pending_ops(account.id)
                reconcile(nm, account, full=pending_left == 0)
                if spelling and not renamed and not pending_left:
                    store.set_meta(f"names:{account.id}", "1")
        except FilesBusy:
            log.info("%s: sync ended while an import had the files", account.id)

    def _note_state(self, error: str, settled: bool, began: float, sent: float) -> None:
        """For imports, which ask whether what is here is also on the server."""
        store, account_id = self.svc.store, self.svc.account.id
        mail_dir = self.svc.nm.mail_dir
        # A name that is no folder here was misread: all of it is in doubt.
        known = self._broken and all((mail_dir / f).is_dir() for f in self._broken)
        named = bool(known) and not self._elsewhere
        if settled or (named and self._caught_up):
            store.set_meta(f"fetched:{account_id}", str(sent))
        if error:
            before = json.loads(store.get_meta(f"partial:{account_id}") or "{}").get("folders")
            # Since when: what goes up to such a folder later is there for all
            # one can know here.
            folders = {f: (before or {}).get(f, began) for f in self._broken} if named else None
            state = {"error": error, "folders": folders}
            store.set_meta(f"partial:{account_id}", json.dumps(state))
        elif settled:
            store.delete_meta(f"partial:{account_id}")

    def _note_behind(self, sent: float) -> None:
        """Since when each folder that mbsync refuses has not synced, for the
        page: "will retry" alone hid one that stood still for five months."""
        store, account = self.svc.store, self.svc.account
        mail_dir = self.svc.nm.mail_dir
        before = store.get_json(f"behind:{account.id}", {})
        since = {}
        for folder in sorted(self._refused):
            changed = mbsync.state_changed(mail_dir / folder)
            # Good until the sync before this one. Without a record of that,
            # what mbsync wrote last: it writes nothing when nothing is new.
            last = before.get("synced", changed) if changed else 0
            since[folder] = before.get("folders", {}).get(folder, last)
        store.set_json(f"behind:{account.id}", {"synced": sent, "folders": since})
        self.status.behind = [
            {"folder": mbsync.display_name(account, f), "since": t, "anew": f in self._anew}
            for f, t in since.items()
        ]

    def _look_again(self, refused: Iterable[str] = ()) -> set[str]:
        """Folders that were made again on the server, and that mbsync has to go
        through once more to have all of their messages."""
        store, key = self.svc.store, f"validity:{self.svc.account.id}"
        mail_dir = self.svc.nm.mail_dir
        known = store.get_json(key, {})
        before = dict(known)
        anew = mbsync_state.start_over(mail_dir, set(refused))
        anew |= mbsync_state.fetch_from_the_first(mail_dir, known)
        if known != before:
            store.set_json(key, known)
        return anew

    def _learn_prefix(self) -> None:
        """Ask the server once, for an account from before 1.4.2, what it puts
        before its folders' names."""
        account = self.svc.account
        if account.prefix is not None:
            return
        try:
            account.prefix = folder_prefix(account.server, self.svc.credential())
        except (ImapError, OAuthError, OSError, imaplib.IMAP4.error) as exc:
            if isinstance(exc, ImapError) and exc.kind == "auth":
                # One refused login a sync is enough: some hosts lock out who
                # tries more.
                raise AuthFailed(self._auth_message()) from exc
            # The sync that follows meets the same trouble, and says so.
            log.warning("%s: could not ask for its folder prefix: %s", account.id, exc)
            return
        self.svc.accounts.save(account)

    def _upload_imports(self, offered: int) -> None:
        """Send imported messages to the server, now that what it has is known
        here: read on another device, moved there or new since the import, a
        message was taken for missing and uploaded a second time. They come
        down with the next sync, which follows at once. A change that the user
        makes meanwhile, later than ``offered``, ends it: that sync makes it."""
        waiting = self.svc.store.count_pending_ops(self.svc.account.id, imports=True)
        if waiting and self._apply_pending(after=offered):
            self.kick()

    def _apply_pending(
        self,
        imports: bool = True,
        after: int | None = None,
        own_name: Callable[[str], str] | None = None,
    ) -> int:
        """Apply queued changes, imported messages with ``imports`` only."""
        svc, st = self.svc, self.status
        uploading = after is not None

        def count(applied: int) -> None:  # more can be queued meanwhile
            left = svc.store.count_pending_ops(svc.account.id, imports=uploading)
            st.progress.count(applied, applied + left)

        st.phase = "uploading" if uploading else "pending"
        if uploading:
            st.progress.step(progress.UPLOAD)
        count(0)

        def stop() -> bool:  # also when another server or credential was set meanwhile
            return self._stop.is_set() or self.svc is not svc

        def more() -> None:
            self._more = True
            self.kick()

        # It logs what it applied. An import's uploads are spread over syncs, so
        # that new mail comes in between: while they go well, the next sync
        # follows this one at once.
        applied, _ = run_pending(
            svc,
            stop,
            more=more,
            imports=imports,
            after=after,
            own_name=own_name,
            on_applied=count,
        )
        self.status.pending = self.svc.store.count_pending_ops(self.svc.account.id)
        return applied

    def _check_credential(self) -> None:
        """Refresh an OAuth token before mbsync needs it, so a revoked or expired
        grant is reported as such rather than as mbsync's failure."""
        if self.svc.account.auth != "oauth":
            return
        try:
            self.svc.credential()
        except OAuthError as exc:
            if exc.kind == "auth":
                raise AuthFailed(str(exc)) from exc
            raise SyncFailed(str(exc)) from exc

    def _auth_message(self) -> str:
        if self.svc.account.auth == "oauth":
            return (
                "The server refused the sign-in token. Sign in with Google again in "
                "Settings → Accounts."
            )
        return (
            "The server rejected the password. Update it in Settings → "
            "Accounts; Gmail, iCloud, Yahoo and Fastmail need an app "
            "password."
        )

    def _mbsync_passes(self) -> bool:
        """Run mbsync until all that the server has is here. True if it got there.

        One pass without a failure brings everything. Only a first download,
        which lasts for hours, has to look again for what came meanwhile, and
        so has an import, which must not upload what has just arrived, and a
        folder that was made again on the server (mbsync_state.py). Each
        pass reads the list of every folder anew, which takes minutes for a
        large mailbox, and up to 1.5.1 a single new message cost one more.
        """
        st = self.status
        deadline = time.time() + self.MAX_RUN_SECONDS
        mail_dir = self.svc.nm.mail_dir
        waiting = mbsync.newcomers(self.svc.account, mail_dir)
        directly = self._downloading  # without the relay
        again: set[str] = set()  # made anew; once for each, should it never end
        while time.time() < deadline and not self._stop.is_set():
            # Re-read each pass: switching between a password and Google sign-in
            # replaces the service (and deletes the old credential) mid-sync.
            account = self.svc.account
            self._check_credential()
            st.phase = "mbsync"
            st.progress.round()
            asked = time.time()
            listed = {} if directly else self._bring_lists()
            st.progress.quick({name for name, whole in listed.items() if not whole})
            config = mbsync.write_config(
                account, self.svc.accounts, self.rate.depth, waiting, asked if listed else None
            )
            mailboxes = {mbsync.server_folder(account, name): name for name in listed}
            started, gave_up = not listed, ""
            broken_before = set(self._broken), self._elsewhere
            pulled_before = st.pulled
            limited = False
            auth_error = ""
            sasl_missing = False
            credential_error = False
            connect_error = ""
            config_error = ""
            errors: dict[str | None, str] = {}  # the first of each folder
            self._refused, self._anew = set(), set()
            remote = 0
            pulled = _PassCount(st)

            def on_event(
                ev: mbsync.Event,
                pulled: _PassCount = pulled,
                mailboxes: dict[str, str] = mailboxes,
                errors: dict[str | None, str] = errors,
            ) -> None:
                nonlocal limited, auth_error, sasl_missing, credential_error, remote
                nonlocal connect_error, config_error, started, gave_up
                if ev.kind == "rate_limit":
                    limited = True
                elif ev.kind == "auth_error":
                    auth_error = ev.value
                elif ev.kind == "sasl_missing":
                    sasl_missing = True
                elif ev.kind == "credential_error":
                    credential_error = True
                elif ev.kind == "connect_error":
                    connect_error = connect_error or ev.value
                elif ev.kind == "config_error":
                    config_error = ev.value
                elif ev.kind == "error":
                    refused = mbsync.refused_folder(ev.value, mail_dir)
                    if refused:
                        self._refused.add(refused)
                        if mbsync.made_anew(ev.value):
                            self._anew.add(refused)
                    folder = mbsync.failed_folder(ev.value)
                    errors.setdefault(refused or folder, ev.value)
                    if folder:
                        self._broken.add(folder)
                    else:
                        self._elsewhere = True
                elif ev.kind == "folder":
                    st.folder = ev.value
                    st.progress.folder(ev.value)
                elif ev.kind == "listing":
                    st.progress.asked()
                elif ev.kind == "near_count":
                    st.progress.near(ev.count)
                elif ev.kind == "pulling":
                    st.progress.pulling()
                elif ev.kind == "far_count":
                    st.progress.far(ev.count)
                    remote += ev.count
                    st.remote_total = max(st.remote_total, remote)
                elif ev.kind == "pulled":
                    pulled.reported(ev.count)
                elif ev.kind == "relay":
                    started = True
                    if ev.value.startswith(relay.GAVE_UP):
                        gave_up = ev.value.removeprefix(relay.GAVE_UP)
                    elif ev.value != relay.STARTED:
                        mailbox, _, what = ev.value.rpartition(f": {relay.WHOLE}")
                        if what and mailbox in mailboxes:
                            st.progress.whole(mailboxes[mailbox])
                        level = logging.INFO if "whole list" in ev.value else logging.DEBUG
                        log.log(level, "%s: %s", self.svc.account.id, ev.value)

            mbsync_journal.mend(mail_dir, self._left_alone)
            # What the last one left, if it was cut short; and the folders as they
            # are now, should none be noted yet.
            self._look_again()
            code = self._run_indexing(
                functools.partial(mbsync.run, config, account.id, on_event, on_start=self._track),
                pulled.indexed,
            )
            if config_error:
                raise ConfigUnread(config_error)
            if sasl_missing:
                raise SyncFailed(
                    "mbsync cannot sign in with OAuth: Cyrus SASL's XOAUTH2 plugin is not "
                    "installed (Debian and Ubuntu: libsasl2-modules-kdexoauth2)."
                )
            if auth_error:
                raise AuthFailed(self._auth_message())
            if credential_error:
                raise SyncFailed(
                    "mbsync could not get this account's password or sign-in token; will try again."
                )
            if code not in (0, 1) or not started or connect_error:
                gave_up = gave_up or connect_error or f"mbsync exited with status {code}"
            if listed and gave_up and code != 0 and not limited and not self._stop.is_set():
                # Once more, as if there were no relay.
                log.warning("%s: syncs without the relay: %s", account.id, gave_up)
                self._broken, self._elsewhere = broken_before
                directly = True
                self._in_vain(listed)
                continue
            if listed:
                self._gave_up = 0
            if connect_error and code != 0:
                # mbsync exits 1 for these too; that is no partial sync.
                raise SyncFailed(f"Cannot reach {account.server.host}: {connect_error}")
            if limited:
                st.rate_limited = True
                self.rate.limited()
                st.phase, st.resume_at = "rate-limited", time.time() + self.rate.backoff
                st.progress.wait()
                log.info(
                    "%s: rate limited; depth %d, waiting %ds",
                    account.id,
                    self.rate.depth,
                    self.rate.backoff,
                )
                self._stop.wait(self.rate.backoff)
                continue
            if code not in (0, 1):
                raise SyncFailed(f"mbsync exited with status {code}")
            anew = self._look_again(self._anew)
            mended = anew & self._anew
            for refusals in (self._refused, self._anew, self._broken):
                refusals -= mended
            if self._anew != self._anew_logged:  # the page names three at most
                self._anew_logged = set(self._anew)
                if self._anew:
                    log.warning("%s: made again, not synced: %s", account.id, sorted(self._anew))
            failed = {folder: error for folder, error in errors.items() if folder not in mended}
            if code == 1 and (failed or not mended):
                # Some folder or message failed; the rest synced. Say so, retry later.
                st.error = self._partly(failed)
                st.error_kind = "partial"
            self.rate.success()
            if waiting or anew - again:  # now that new mail is here, these as well
                waiting, again = [], again | anew
                self._index_incrementally()
                continue
            once = code == 0 and not (
                self._downloading or self.svc.store.count_pending_ops(account.id, imports=True)
            )
            if st.pulled == pulled_before or once:
                self._caught_up = True  # nothing left to pull, maybe with a failure
                return code == 0
            self._index_incrementally()
        return False  # out of time, or stopping

    def _partly(self, errors: dict[str | None, str]) -> str:
        """What to say of a sync in which these went wrong."""
        if errors.keys() - self._anew or not errors:
            why = next((e for folder, e in errors.items() if folder not in self._anew), "")
            return "Some messages could not be synced; will retry." + (f" ({why})" if why else "")
        names = [mbsync.display_name(self.svc.account, f) for f in sorted(self._anew)]
        named = ", ".join(names[:3]) + (f" and {len(names) - 3} more" if len(names) > 3 else "")
        return (
            f"Not synced: {named}. Deleted and made again on the server, or the server was moved: "
            "the messages here are from before, and stay as they are. How to go on: see "
            '"A folder that was made again on the server" in docs/deployment.md.'
        )

    def _rest(self, folders: Iterable[str]) -> None:
        """Sync these without the relay for a day."""
        server = mbsync.server_id(self.svc.account)
        until = time.time() + self.REST
        self._directly.update({(server, name): until for name in folders})

    def _in_vain(self, folders: Iterable[str]) -> None:
        """The relay was of no use for these. Not for ever: it takes time."""
        self._gave_up += 1
        if self._gave_up >= self.GAVE_UP:
            self._gave_up = 0
            self._rest(folders)

    def _bring_lists(self) -> dict[str, bool]:
        """Bring the lists of large folders up to date, for the relay to hand to
        mbsync. Returns those folders, each with whether the server has to give
        its whole list all the same; none, and mbsync asks as ever."""
        svc, account, now = self.svc, self.svc.account, time.time()
        server = mbsync.server_id(account)
        pace = svc.store.get_json(f"pace:{account.id}", {})
        slow = {
            name: known["list"]
            for name, known in (pace.get("folders") or {}).items()
            if known.get("list", 0) >= lists.SLOW and self._directly.get((server, name), 0) < now
        }
        listed: dict[str, bool] = {}
        if not slow:
            return listed
        try:
            conn = connect(account.server, svc.credential())
        except (ImapError, OAuthError, OSError, ValueError, imaplib.IMAP4.error) as exc:
            if isinstance(exc, ImapError) and exc.kind == "auth":
                # One refused login a sync is enough, see _learn_prefix.
                raise AuthFailed(self._auth_message()) from exc
            # The sync that follows meets the same trouble, and says so.
            log.warning("%s: could not ask what has changed: %s", account.id, exc)
            return listed
        self._asks = conn
        try:
            if not lists.able(conn):
                self._rest(slow)
            else:
                with socket_timeout(conn.sock, SEARCH_TIMEOUT):
                    for name, whole_takes in slow.items():
                        if self._stop.is_set():
                            break
                        why = self._bring_list(conn, name, whole_takes)
                        if why is not None:
                            listed[name] = bool(why)
                if not listed and not self._stop.is_set():
                    self._in_vain(slow)
            with contextlib.suppress(imaplib.IMAP4.error, OSError):
                conn.logout()
        except (OSError, ValueError, imaplib.IMAP4.error) as exc:
            with contextlib.suppress(OSError):
                conn.shutdown()  # it would wait for the answer to a LOGOUT, too
            if not self._stop.is_set():
                log.warning("%s: could not ask what has changed: %s", account.id, exc)
                self._in_vain(slow)
            return {}
        finally:
            self._asks = None
        return listed

    def _bring_list(self, conn: imaplib.IMAP4, name: str, whole_takes: float) -> str | None:
        """One of them: why the server has to give the whole list, if it has to.
        None without an answer."""
        account = self.svc.account
        book = lists.Book(
            self.svc.accounts.lists_dir(account.id),
            mbsync.server_id(account),
            mbsync.server_folder(account, name),
        ).load()
        began = time.monotonic()
        try:
            why = lists.prepare(conn, book)
        except (lists.NotNow, lists.Unable) as exc:
            log.info("%s: no list of %s: %s", account.id, name, exc)
            if isinstance(exc, lists.Unable):
                self._rest([name])
            return None
        if why:
            log.info("%s: the whole list of %s: %s", account.id, name, why)
        took = time.monotonic() - began
        if took > whole_takes + lists.LONGER and book.told < lists.FEW:
            log.info("%s: the whole list of %s is quicker to have", account.id, name)
            self._rest([name])
        return why

    def _track(self, proc: subprocess.Popen[str]) -> None:
        self._proc = proc
        if self._stop.is_set():  # since the last look at it: end() saw no mbsync
            proc.terminate()
        self.status.progress.reads(functools.partial(mbsync.bytes_read, proc.pid))

    def _first_download_running(self) -> bool:
        """Whether this account's mail is still coming down for the first time.

        Our marker says so. It is set when a sync starts on an empty index, or
        on a Gmail account whose first download is under way (its own marker,
        which also keeps the INBOX mirror); it stays over a restart, and
        `_end_download` ends it.
        """
        mail_dir = self.svc.nm.mail_dir
        marker = mail_dir / DOWNLOADING
        gmail = mbsync.first_download(mail_dir)
        if marker.exists():
            failed = mbsync.read_marker(marker)
            unseen = gmail and not mbsync.all_mail_synced(self.svc.account, mail_dir)
            if (failed == OVER_141 and unseen) or (gmail and failed < 0 and self._nothing_came()):
                # Its All Mail has a name that is not plain ASCII, and the inbox
                # was taken for all there is. Or mbsync never got as far as the
                # server: up to 1.7.1, a config file it may not read counted as a
                # failing folder. The download only begins now.
                failed = 0
                marker.write_text("0")
            if failed >= 0:
                return True
            if gmail:  # over, though the mirror is not retired yet
                return False
            marker.unlink(missing_ok=True)
        elif gmail:
            marker.touch()
            return True
        try:
            # Strict: a count that fails is not an empty index (Notmuch.count
            # reads a failure as 0, and would mark a settled account).
            out = self.svc.nm.text("count", "--exclude=false", "--", "*", check=True).strip()
        except NotmuchError:
            return False
        empty = out == "0"
        if empty and mbsync.has_state(self.svc.account, mail_dir):
            # Synced before: there is no mail, or it was never indexed.
            empty = mbsync.has_mail(mail_dir)
        if empty:
            mail_dir.mkdir(parents=True, exist_ok=True)
            marker.touch()
        return empty

    def _nothing_came(self) -> bool:
        mail_dir = self.svc.nm.mail_dir
        return not mbsync.has_state(self.svc.account, mail_dir) and not mbsync.has_mail(mail_dir)

    def _end_download(self, settled: bool) -> None:
        """End the first download when it is over, at the end of a sync.

        Over means that mbsync found nothing left to pull and reported no
        failure. A folder that can never be read would keep it from that for
        good, so it is also over after FAILED_SYNCS syncs that pulled nothing
        and failed. Too early costs little (mail shows between mbsync runs
        instead of every 30 s); too late risks labels, see `_run_indexing`.
        """
        marker = self.svc.nm.mail_dir / DOWNLOADING
        if not self._downloading or not marker.exists():
            return
        if not settled:
            if not self._caught_up or self.status.pulled:
                return  # still coming down
            failed = mbsync.read_marker(marker) + 1
            if failed < self.FAILED_SYNCS:
                marker.write_text(str(failed))
                return
            log.info("%s: first download over; a folder keeps failing", self.svc.account.id)
        if mbsync.first_download(self.svc.nm.mail_dir):
            marker.write_text(str(OVER))  # or Gmail's marker would start it again
        else:
            marker.unlink(missing_ok=True)

    def _run_indexing(self, run: Callable[[], int], on_indexed: Callable[[int], None]) -> int:
        """Run mbsync, indexing what it has written every INDEX_EVERY seconds
        during a first download; otherwise just run it.

        A timer, not mbsync's output, decides when: isync prints its progress
        counter only to a terminal, and through a pipe says nothing between
        opening a folder and its final summary, which for a first download of
        a large mailbox is hours (live, 2026-12-21). mbsync writes each message
        to tmp/ and renames it into place, so the index never sees half a file.

        Only during a first download: a `notmuch new` racing mbsync's rename
        of a file from new/ to cur/ (the user read it elsewhere) can miss the
        file in both and drop the message, with its labels, from the index.
        Until the first download settles there are no labels of the user's to
        lose; afterwards indexing waits for mbsync, as it did before.
        """
        if not self._downloading:
            return run()
        done = threading.Event()

        def index_while_running() -> None:
            while not done.wait(self.INDEX_EVERY) and not self._stop.is_set():
                try:
                    added = self._index_incrementally(files_moving=True)
                    if folder := self.status.folder:  # spelled as it is on disk
                        here = mbsync.count_messages(self.svc.nm.mail_dir / folder)
                        self.status.progress.here(folder, here)
                except Exception:  # never let the indexer take the sync down
                    log.exception("Incremental index of %s crashed", self.svc.account.id)
                    continue
                if added:
                    on_indexed(added)

        indexer = threading.Thread(
            target=index_while_running, name=f"index-{self.svc.account.id}", daemon=True
        )
        indexer.start()
        try:
            return run()
        finally:
            done.set()
            indexer.join()

    def _index_incrementally(self, files_moving: bool = False) -> int:
        """Index what has arrived so far, tagging only the new messages.

        Returns how many messages were new to the index.
        """
        try:
            self.svc.nm.new(files_moving=files_moving)
            added = self.svc.nm.count("tag:new", include_excluded=True)
            reconcile(self.svc.nm, self.svc.account, full=False)
            self.svc.invalidate_counts()
            return added
        except NotmuchError as exc:
            log.warning("Incremental index of %s failed: %s", self.svc.account.id, exc)
            return 0

    def _gmail_labels(self) -> None:
        from metomail.gmail import LabelSync
        from metomail.imap import ImapError

        try:
            account_id = self.svc.account.id
            LabelSync(
                self.svc.account,
                self.svc.nm,
                self.svc.credential(),
                on_progress=self.status.progress.count,
                busy=lambda: self.svc.store.count_pending_ops(account_id, imports=False) > 0,
            ).run()
        except (
            ImapError,
            imaplib.IMAP4.error,
            OAuthError,
            OSError,
            RuntimeError,
            ValueError,
        ) as exc:
            log.warning("Gmail label import for %s failed: %s", self.svc.account.id, exc)


class SyncEngine:
    """Owns one worker per account."""

    def __init__(
        self,
        interval: int,
        synced: Callable[[AccountService, bool], None] = lambda svc, whole: None,
    ):
        self.interval = interval
        self.synced = synced
        self.workers: dict[str, AccountWorker] = {}
        self._ending = False
        self._lock = threading.Lock()

    def ensure(self, svc: AccountService, start: bool = True) -> AccountWorker:
        with self._lock:
            worker = self.workers.get(svc.account.id)
            if worker is None:
                worker = AccountWorker(svc, self.interval, self.synced)
                self.workers[svc.account.id] = worker
            else:
                worker.svc = svc
            if start and not self._ending:
                worker.start()
            return worker

    def remove(self, account_id: str) -> AccountWorker | None:
        """Stop and forget an account's worker; the caller holds its lock next."""
        with self._lock:
            worker = self.workers.pop(account_id, None)
        if worker and not worker.stop():
            log.error("Sync worker for %s did not stop in time", account_id)
        return worker

    def get(self, account_id: str) -> AccountWorker | None:
        return self.workers.get(account_id)

    def end(self) -> None:
        """Ask all workers to stop, without waiting; none starts after this."""
        with self._lock:
            self._ending = True
            workers = list(self.workers.values())
        for w in workers:
            w.end()

    def stop(self) -> None:
        self.end()  # all at once: they need not wait for one another
        with self._lock:
            workers = list(self.workers.values())
            self.workers.clear()
        for w in workers:
            w.stop()
