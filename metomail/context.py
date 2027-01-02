"""The objects a running server shares between requests."""

from __future__ import annotations

import logging
import shutil
import threading

from metomail import outbox
from metomail.accounts import Account, Accounts
from metomail.agents import AgentTokens
from metomail.attachments import AttachmentReader
from metomail.auth import Auth
from metomail.importer import ImportJobs
from metomail.maildir import write_notmuch_config
from metomail.oauth import Flows
from metomail.service import AccountService
from metomail.settings import Settings
from metomail.store import Store
from metomail.sync import SyncEngine
from metomail.translate import Translator

log = logging.getLogger("metomail")


class AppContext:
    def __init__(self, settings: Settings, start_sync: bool = True):
        settings.ensure_dirs()
        self.settings = settings
        self.store = Store(settings.db_path)
        self.auth = Auth(self.store, enabled=settings.auth_enabled)
        self.agents = AgentTokens(self.store, settings.agent_recipients_per_hour)
        self.accounts = Accounts(self.store, settings)
        self.documents = AttachmentReader()
        self.engine = SyncEngine(settings.sync_interval, synced=self.documents.look)
        self.translator = Translator.from_env()
        self.start_sync = start_sync
        self.stopping = False  # the server is about to stop: streams end
        self.oauth_flows = Flows()
        self.imports = ImportJobs()
        self._services: dict[str, AccountService] = {}
        self._lock = threading.Lock()

    def start(self) -> None:
        self._clean_leftovers()
        for account in self.accounts.all():
            outbox.tidy(self.accounts.dir(account.id) / "outbox")
            self.attach(account)

    # Credentials of an account whose record is gone (its deletion could not
    # stop the sync in time and left them, or the process died midway).
    _SECRETS = ("imap-password", "smtp-password", "oauth.json", "oauth-token.json")

    def _clean_leftovers(self) -> None:
        """Finish interrupted deletions; nothing ever cleaned these up before
        (robustness audit). Mail directories are never removed by guessing."""
        known = {a.id for a in self.accounts.all()}
        for root in (self.settings.accounts_dir, self.settings.mail_root):
            for path in root.glob(".deleting-*"):
                shutil.rmtree(path, ignore_errors=True)
                log.info("Removed %s, left by an interrupted deletion", path.name)
        for path in self.settings.accounts_dir.iterdir():
            if path.is_dir() and not path.name.startswith(".") and path.name not in known:
                self.accounts.empty_outbox(path.name)
                for name in self._SECRETS:
                    if (path / name).exists():
                        (path / name).unlink()
                        log.warning("Removed %s of the deleted account %s", name, path.name)

    def begin_stop(self) -> None:
        """The server is about to stop. End what would keep it waiting, and
        every running mbsync: if a request takes longer than the time there
        is, stop() is never reached."""
        self.stopping = True
        self.engine.end()
        self.documents.end()

    def stop(self) -> None:
        self.begin_stop()
        self.imports.stop()
        self.engine.stop()
        self.documents.stop()
        self.store.close()

    def attach(self, account: Account) -> AccountService:
        """Create (or refresh) the service and sync worker for an account."""
        # Reads must work before the first sync has run (after a restart, an
        # import or a restore), and they need the account's notmuch config.
        if not self.accounts.notmuch_config(account.id).exists():
            write_notmuch_config(account, self.accounts)
        with self._lock:
            worker = self.engine.get(account.id)
            svc = AccountService(
                account, self.accounts, self.store, kick=worker.kick if worker else None
            )
            before = self._services.get(account.id)
            if before:  # it knows how far the reading of attachments is
                svc.documents = before.documents
            self._services[account.id] = svc
        worker = self.engine.ensure(svc, start=self.start_sync)
        svc._kick = worker.kick
        if self.start_sync and not account.sync_enabled:
            self.documents.look(svc)  # the others are, after every sync
        return svc

    def detach(self, account_id: str) -> threading.Lock | None:
        """Stop an account's sync worker and import. Returns the lock that owns
        its Maildir."""
        if not self.imports.cancel(account_id):
            log.error("The import into %s did not stop in time", account_id)
        self.imports.forget(account_id)
        worker = self.engine.remove(account_id)
        self.documents.drop(account_id)
        with self._lock:
            self._services.pop(account_id, None)
        return worker.lock if worker else None

    def service(self, account_id: str) -> AccountService | None:
        with self._lock:
            svc = self._services.get(account_id)
        if svc is None:
            account = self.accounts.get(account_id)
            if account is None:
                return None
            svc = self.attach(account)
        return svc
