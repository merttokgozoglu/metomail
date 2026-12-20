"""Keeping each account's Maildir in step with its server.

One worker thread per account. A worker sleeps until its interval elapses or
something wakes it (a user action, the Sync button, a new account), then runs
one sync:

1. regenerate the mbsync and notmuch configs from the account record;
2. apply queued changes on the server (moves, deletions, Gmail labels, Sent
   copies), through IMAP, before mbsync sees anything;
3. run mbsync, repeating while it makes progress, adapting its pipeline
   depth to the server's rate limits (AIMD), indexing new mail as it lands so
   a long first sync is usable before it finishes;
4. index, and bring folder-derived tags in line with the files (skipped
   while changes are still queued, so it cannot undo them);
5. for Gmail, import label changes.
"""

from __future__ import annotations

import functools
import json
import logging
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from metomail import mbsync
from metomail.actions import run_pending
from metomail.gmail import begin_first_download, retire_inbox_mirror
from metomail.maildir import ensure_database, reconcile, write_notmuch_config
from metomail.notmuch import NotmuchError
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
    phase: str = ""  # pending | mbsync | indexing | labels | rate-limited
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
        # A terminal gets a running total; keep the largest.
        with self._lock:
            self._reported = max(self._reported, n)
            self._show()

    def _show(self) -> None:
        self._status.pulled = self._before + max(self._indexed, self._reported)


class AuthFailed(Exception):
    pass


class SyncFailed(Exception):
    pass


class AccountWorker:
    MAX_RUN_SECONDS = 6 * 3600
    INDEX_EVERY = 30

    def __init__(self, svc: AccountService, interval: int):
        self.svc = svc
        self.interval = interval
        self.status = SyncStatus()
        self.lock = threading.Lock()  # held for the whole sync: owns the Maildir
        self._wake = threading.Event()
        self._stop = threading.Event()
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

    def stop(self, timeout: float = 30) -> bool:
        """Stop the worker, killing a running mbsync. True once it has exited.

        mbsync must not outlive its account: if the Maildir disappears under a
        running mbsync while its sync state survives, the missing files look
        like deletions and are expunged on the server.
        """
        self._stop.set()
        self._wake.set()
        proc = self._proc
        if proc is not None and proc.poll() is None:
            proc.terminate()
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
            try:
                write_notmuch_config(account, accounts)
                ensure_database(self.svc.nm)
                # Server changes first (moves, deletions, Sent copies), then
                # mbsync mirrors the result. Changes queued while mbsync runs
                # wake the worker again and go out on the next pass.
                gmail = account.topology == "allmail"
                if gmail:
                    begin_first_download(account, self.svc.nm.mail_dir)
                self._apply_pending()
                settled = self._mbsync_passes()
                st.phase = "indexing"
                self.svc.nm.new()
                if gmail and retire_inbox_mirror(account, self.svc.nm, settled):
                    self.svc.nm.new()
                pending_left = self.svc.store.count_pending_ops(account.id)
                reconcile(self.svc.nm, account, full=pending_left == 0)
                if account.topology == "allmail" and account.gmail_labels:
                    st.phase = "labels"
                    self._gmail_labels()
                st.state, st.last_success = "idle", time.time()
                if st.error_kind != "partial":
                    st.error = ""
            except AuthFailed as exc:
                st.state, st.error, st.error_kind = "error", str(exc), "auth"
            except SyncFailed as exc:
                st.state, st.error, st.error_kind = "error", str(exc), "server"
                log.warning("Sync of %s stopped: %s", account.id, exc)
            except (NotmuchError, OSError) as exc:
                st.state, st.error, st.error_kind = "error", str(exc), "local"
                log.error("Sync of %s failed: %s", account.id, exc)
            except Exception as exc:  # never leave the status stuck on "syncing"
                st.state, st.error, st.error_kind = "error", f"Unexpected error: {exc}", "bug"
                log.exception("Sync of %s crashed", account.id)
            finally:
                st.phase, st.folder = "", ""
                st.finished_at = time.time()
                st.pending = self.svc.store.count_pending_ops(account.id)
                self.svc.invalidate_counts()

    def _apply_pending(self) -> None:
        self.status.phase = "pending"
        run_pending(self.svc)  # logs what it applied
        self.status.pending = self.svc.store.count_pending_ops(self.svc.account.id)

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
        """Run mbsync until a pass pulls nothing. True if it got there."""
        st = self.status
        deadline = time.time() + self.MAX_RUN_SECONDS
        idle_passes = 0
        while time.time() < deadline and not self._stop.is_set():
            # Re-read each pass: switching between a password and Google sign-in
            # replaces the service (and deletes the old credential) mid-sync.
            account = self.svc.account
            self._check_credential()
            config = mbsync.write_config(account, self.svc.accounts, self.rate.depth)
            st.phase = "mbsync"
            pulled_before = st.pulled
            limited = False
            auth_error = ""
            sasl_missing = False
            credential_error = False
            connect_error = ""
            first_error = ""
            remote = 0
            pulled = _PassCount(st)

            def on_event(ev: mbsync.Event, pulled: _PassCount = pulled) -> None:
                nonlocal limited, auth_error, sasl_missing, credential_error, remote
                nonlocal connect_error, first_error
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
                elif ev.kind == "error":
                    first_error = first_error or ev.value
                elif ev.kind == "folder":
                    st.folder = ev.value
                elif ev.kind == "far_count":
                    remote += ev.count
                    st.remote_total = max(st.remote_total, remote)
                elif ev.kind == "pulled":
                    pulled.reported(ev.count)

            code = self._run_indexing(
                functools.partial(mbsync.run, config, account.id, on_event, on_start=self._track),
                pulled.indexed,
            )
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
            if connect_error and code != 0:
                # mbsync exits 1 for these too; that is no partial sync.
                raise SyncFailed(f"Cannot reach {account.imap.host}: {connect_error}")
            if limited:
                st.rate_limited = True
                self.rate.limited()
                st.phase = "rate-limited"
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
            if code == 1:
                # Some folder or message failed; the rest synced. Say so, retry later.
                st.error = "Some messages could not be synced; will retry." + (
                    f" ({first_error})" if first_error else ""
                )
                st.error_kind = "partial"
            self.rate.success()
            if st.pulled == pulled_before:
                idle_passes += 1
                if idle_passes >= 1:
                    return code == 0
            else:
                idle_passes = 0
                self._index_incrementally()
        return False  # out of time, or stopping

    def _track(self, proc: subprocess.Popen[str]) -> None:
        self._proc = proc

    def _run_indexing(self, run: Callable[[], int], on_indexed: Callable[[int], None]) -> int:
        """Run mbsync, indexing what it has written every INDEX_EVERY seconds.

        A timer, not mbsync's output, decides when: isync prints its progress
        counter only to a terminal, and through a pipe says nothing between
        opening a folder and its final summary, which for a first download of
        a large mailbox is hours (live, 2026-12-21). mbsync writes each message
        to tmp/ and renames it into place, so the index never sees half a file.
        """
        done = threading.Event()

        def index_while_running() -> None:
            while not done.wait(self.INDEX_EVERY):
                try:
                    added = self._index_incrementally()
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

    def _index_incrementally(self) -> int:
        """Index what has arrived so far, tagging only the new messages.

        Returns how many messages were new to the index.
        """
        try:
            self.svc.nm.new()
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
                busy=lambda: self.svc.store.count_pending_ops(account_id) > 0,
            ).run()
        except (ImapError, OAuthError, OSError, RuntimeError) as exc:
            log.warning("Gmail label import for %s failed: %s", self.svc.account.id, exc)


class SyncEngine:
    """Owns one worker per account."""

    def __init__(self, interval: int):
        self.interval = interval
        self.workers: dict[str, AccountWorker] = {}
        self._lock = threading.Lock()

    def ensure(self, svc: AccountService, start: bool = True) -> AccountWorker:
        with self._lock:
            worker = self.workers.get(svc.account.id)
            if worker is None:
                worker = AccountWorker(svc, self.interval)
                self.workers[svc.account.id] = worker
            else:
                worker.svc = svc
            if start:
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

    def stop(self) -> None:
        with self._lock:
            workers = list(self.workers.values())
            self.workers.clear()
        for w in workers:
            w.stop()
