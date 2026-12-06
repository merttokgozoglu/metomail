"""Mail accounts: what they are, where their files live, how they are stored.

An account is one IMAP mailbox (plus the SMTP server used to send as it). Each
account is isolated on disk, with its own Maildir, its own notmuch database
and its own generated sync configuration::

    <data>/accounts/<id>/imap-password   0600, read by mbsync through PassCmd
    <data>/accounts/<id>/smtp-password   0600, only when it differs from IMAP
    <data>/accounts/<id>/mbsyncrc        generated
    <data>/accounts/<id>/notmuch-config  generated
    <data>/mail/<id>/                    Maildir + .notmuch database

Account metadata (servers, folder roles) is kept in the store; passwords are
kept only in those files, never in the database or in any API response.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

from metomail.settings import Settings
from metomail.store import Store

Security = Literal["ssl", "starttls", "none"]
Topology = Literal["folders", "allmail"]

ROLES = ("inbox", "sent", "drafts", "trash", "spam", "archive", "all", "flagged", "important")

_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_HOST_RE = re.compile(r"^[A-Za-z0-9.\-]+$|^\[[0-9a-fA-F:.]+\]$")


class AccountError(ValueError):
    pass


@dataclass
class Server:
    host: str
    port: int
    security: Security = "ssl"
    username: str = ""

    def validate(self, what: str) -> None:
        if not self.host or not _HOST_RE.match(self.host) or len(self.host) > 253:
            raise AccountError(f"{what} host is not a valid host name")
        if not 1 <= int(self.port) <= 65535:
            raise AccountError(f"{what} port must be between 1 and 65535")
        if self.security not in ("ssl", "starttls", "none"):
            raise AccountError(f"{what} security must be ssl, starttls or none")
        if not self.username or any(c in self.username for c in "\r\n\0"):
            raise AccountError(f"{what} user name is required")


@dataclass
class Account:
    id: str
    email: str
    imap: Server
    smtp: Server | None = None
    name: str = ""
    provider: str = "generic"
    topology: Topology = "folders"
    roles: dict[str, str] = field(default_factory=dict)
    separator: str = "/"
    gmail_labels: bool = False
    signature: str = ""
    sync_enabled: bool = True
    # File a copy of sent mail in Sent. Off for providers that do it themselves.
    save_sent: bool = True
    created: float = field(default_factory=time.time)

    @property
    def addresses(self) -> list[str]:
        return [self.email]

    @property
    def from_header(self) -> str:
        from email.utils import formataddr

        return formataddr((self.name, self.email)) if self.name else self.email

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Account:
        data = dict(data)
        data["imap"] = Server(**data["imap"])
        data["smtp"] = Server(**data["smtp"]) if data.get("smtp") else None
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in data.items() if k in known})

    def public(self) -> dict[str, Any]:
        """What the API may show. Never includes credentials."""
        d = self.to_dict()
        d["roles"] = dict(self.roles)
        return d

    def validate(self) -> None:
        if not _ID_RE.match(self.id):
            raise AccountError("Invalid account id")
        if not _EMAIL_RE.match(self.email) or len(self.email) > 254:
            raise AccountError("Enter a valid email address")
        if any(c in self.name for c in "\r\n"):
            raise AccountError("Name must be a single line")
        self.imap.validate("IMAP")
        if self.smtp:
            self.smtp.validate("SMTP")
        if self.topology not in ("folders", "allmail"):
            raise AccountError("Unknown folder topology")
        for role, folder in self.roles.items():
            if role not in ROLES or not folder or any(c in folder for c in '\r\n"\\\0'):
                raise AccountError(f"Invalid folder for role {role!r}")


def slugify(email: str) -> str:
    local, _, domain = email.lower().partition("@")
    base = re.sub(r"[^a-z0-9]+", "-", f"{local}-{domain.split('.')[0]}").strip("-")
    return (base or "account")[:32].strip("-") or "account"


def _write_secret(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(value)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


class Accounts:
    """Account records in the store, and the files that belong to them."""

    def __init__(self, store: Store, settings: Settings):
        self.store = store
        self.settings = settings
        self._lock = threading.Lock()

    # --- paths ----------------------------------------------------------------

    def dir(self, account_id: str) -> Path:
        return self.settings.accounts_dir / account_id

    def mail_dir(self, account_id: str) -> Path:
        return self.settings.mail_root / account_id

    def notmuch_config(self, account_id: str) -> Path:
        return self.dir(account_id) / "notmuch-config"

    def mbsyncrc(self, account_id: str) -> Path:
        return self.dir(account_id) / "mbsyncrc"

    def password_file(self, account_id: str, kind: Literal["imap", "smtp"] = "imap") -> Path:
        return self.dir(account_id) / f"{kind}-password"

    # --- records --------------------------------------------------------------

    def all(self) -> list[Account]:
        rows = self.store.query("SELECT data FROM accounts ORDER BY position, id")
        return [Account.from_dict(json.loads(r["data"])) for r in rows]

    def get(self, account_id: str) -> Account | None:
        rows = self.store.query("SELECT data FROM accounts WHERE id = ?", (account_id,))
        return Account.from_dict(json.loads(rows[0]["data"])) if rows else None

    def require(self, account_id: str) -> Account:
        account = self.get(account_id)
        if account is None:
            raise KeyError(account_id)
        return account

    def new_id(self, email: str) -> str:
        base = slugify(email)
        existing = {a.id for a in self.all()}
        candidate, n = base, 2
        while candidate in existing:
            candidate = f"{base[:36]}-{n}"
            n += 1
        return candidate

    def save(
        self, account: Account, imap_password: str | None = None, smtp_password: str | None = None
    ) -> Account:
        account.validate()
        with self._lock:
            exists = self.get(account.id) is not None
            if not exists and imap_password is None:
                raise AccountError("A password is required for a new account")
            if imap_password is not None:
                _write_secret(self.password_file(account.id, "imap"), imap_password)
            if smtp_password is not None:
                if smtp_password:
                    _write_secret(self.password_file(account.id, "smtp"), smtp_password)
                else:
                    self.password_file(account.id, "smtp").unlink(missing_ok=True)
            data = json.dumps(account.to_dict())
            if exists:
                self.store.execute("UPDATE accounts SET data = ? WHERE id = ?", (data, account.id))
            else:
                position = len(self.all())
                self.store.execute(
                    "INSERT INTO accounts (id, position, data) VALUES (?, ?, ?)",
                    (account.id, position, data),
                )
            self.mail_dir(account.id).mkdir(parents=True, exist_ok=True)
        return account

    def password(self, account_id: str, kind: Literal["imap", "smtp"] = "imap") -> str:
        path = self.password_file(account_id, kind)
        if kind == "smtp" and not path.exists():
            path = self.password_file(account_id, "imap")
        return path.read_text()

    def forget(self, account_id: str) -> None:
        """Remove the account's records, leaving its files for delete()."""
        with self._lock:
            self.store.execute("DELETE FROM accounts WHERE id = ?", (account_id,))
            self.store.execute("DELETE FROM label_settings WHERE account = ?", (account_id,))
            self.store.execute("DELETE FROM pending_ops WHERE account = ?", (account_id,))

    def delete(self, account_id: str, delete_mail: bool = False) -> None:
        self.forget(account_id)
        with self._lock:
            for path, wanted in (
                (self.dir(account_id), True),
                (self.mail_dir(account_id), delete_mail),
            ):
                if wanted and path.exists():
                    # Rename first: whatever still holds a path into the old
                    # tree sees it vanish at once instead of half-deleted.
                    doomed = path.with_name(f".deleting-{path.name}-{time.time_ns()}")
                    os.rename(path, doomed)
                    shutil.rmtree(doomed, ignore_errors=True)

    def reorder(self, ids: list[str]) -> None:
        with self.store.transaction() as conn:
            for position, account_id in enumerate(ids):
                conn.execute(
                    "UPDATE accounts SET position = ? WHERE id = ?", (position, account_id)
                )
