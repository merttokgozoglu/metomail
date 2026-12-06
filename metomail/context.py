"""The objects a running server shares between requests."""

from __future__ import annotations

import logging
import threading

from metomail.accounts import Account, Accounts
from metomail.auth import Auth
from metomail.maildir import write_notmuch_config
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
        self.accounts = Accounts(self.store, settings)
        self.engine = SyncEngine(settings.sync_interval)
        self.translator = Translator.from_env()
        self.start_sync = start_sync
        self._services: dict[str, AccountService] = {}
        self._lock = threading.Lock()

    def start(self) -> None:
        for account in self.accounts.all():
            self.attach(account)

    def stop(self) -> None:
        self.engine.stop()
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
            self._services[account.id] = svc
        worker = self.engine.ensure(svc, start=self.start_sync)
        svc._kick = worker.kick
        return svc

    def detach(self, account_id: str) -> threading.Lock | None:
        """Stop an account's sync worker. Returns the lock that owns its Maildir."""
        worker = self.engine.remove(account_id)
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
