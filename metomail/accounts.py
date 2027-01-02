"""Mail accounts: what they are, where their files live, how they are stored.

An account is one IMAP mailbox (plus the SMTP server used to send as it), or a
*local archive*: a mailbox with no server at all, filled by importing exports
and backups (``metomail.importer``), for providers without IMAP such as Tuta
and for mail of servers that are gone. Each account is isolated on disk, with
its own Maildir, its own notmuch database and its own generated sync
configuration::

    <data>/accounts/<id>/imap-password   0600, read by mbsync through PassCmd
    <data>/accounts/<id>/smtp-password   0600, only when it differs from IMAP
    <data>/accounts/<id>/oauth*.json     0600, instead of passwords for accounts
                                         that sign in with Google (metomail.oauth)
    <data>/accounts/<id>/mbsyncrc        generated
    <data>/accounts/<id>/notmuch-config  generated
    <data>/mail/<id>/                    Maildir + .notmuch database

Account metadata (servers, folder roles) is kept in the store; passwords and
tokens are kept only in those files, never in the database or in any API
response.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

from metomail import oauth
from metomail.credentials import Bearer, Credential, Password, write_private
from metomail.settings import Settings
from metomail.store import Store

log = logging.getLogger("metomail.accounts")

Security = Literal["ssl", "starttls", "none"]
Topology = Literal["folders", "allmail"]
AuthMethod = Literal["password", "oauth"]
Kind = Literal["imap", "local"]

ROLES = ("inbox", "sent", "drafts", "trash", "spam", "archive", "all", "flagged", "important")

# The folders of a local archive. Plain ASCII names: the Maildir is all there
# is, so they are both the "server" and the local names.
LOCAL_ROLES = {
    "inbox": "INBOX",
    "sent": "Sent",
    "drafts": "Drafts",
    "trash": "Trash",
    "spam": "Spam",
    "archive": "Archive",
}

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
    # None for a local archive, which has no server.
    imap: Server | None
    smtp: Server | None = None
    name: str = ""
    provider: str = "generic"
    topology: Topology = "folders"
    roles: dict[str, str] = field(default_factory=dict)
    separator: str = "/"
    # What the server puts before every folder of the user's ("INBOX."), by its
    # NAMESPACE. None: not asked yet (accounts from before 1.4.2).
    prefix: str | None = None
    gmail_labels: bool = False
    signature: str = ""
    sync_enabled: bool = True
    # File a copy of sent mail in Sent. Off for providers that do it themselves.
    save_sent: bool = True
    # How it signs in: a password, or an OAuth grant (Google only, for now).
    auth: AuthMethod = "password"
    # "local": no server; the Maildir is the source of truth (metomail.localstore).
    kind: Kind = "imap"
    created: float = field(default_factory=time.time)

    @property
    def local(self) -> bool:
        return self.kind == "local"

    @property
    def server(self) -> Server:
        """The IMAP server; an error for a local archive, which has none."""
        if self.imap is None:
            raise AccountError("This account is a local archive and has no server")
        return self.imap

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
        data["imap"] = Server(**data["imap"]) if data.get("imap") else None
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
        if self.kind not in ("imap", "local"):
            raise AccountError("Unknown account kind")
        if self.local:
            if self.imap is not None or self.smtp is not None:
                raise AccountError("A local archive has no mail server")
            if self.topology != "folders" or self.auth != "password":
                raise AccountError("A local archive keeps plain folders and signs in nowhere")
        elif self.imap is None:
            raise AccountError("IMAP server settings are required")
        else:
            self.imap.validate("IMAP")
        if self.smtp:
            self.smtp.validate("SMTP")
        if self.topology not in ("folders", "allmail"):
            raise AccountError("Unknown folder topology")
        if self.auth not in ("password", "oauth"):
            raise AccountError("Unknown sign-in method")
        if self.auth == "oauth" and self.imap is not None:
            try:
                oauth.check_server(self.imap, "imap")
                if self.smtp:
                    oauth.check_server(self.smtp, "smtp")
            except oauth.OAuthError as exc:
                raise AccountError(str(exc)) from exc
        for role, folder in self.roles.items():
            if role not in ROLES or not folder or any(c in folder for c in '\r\n"\\\0'):
                raise AccountError(f"Invalid folder for role {role!r}")


def slugify(email: str) -> str:
    local, _, domain = email.lower().partition("@")
    base = re.sub(r"[^a-z0-9]+", "-", f"{local}-{domain.split('.')[0]}").strip("-")
    return (base or "account")[:32].strip("-") or "account"


class Accounts:
    """Account records in the store, and the files that belong to them."""

    def __init__(self, store: Store, settings: Settings):
        self.store = store
        self.settings = settings
        self._lock = threading.RLock()  # record_role saves under it

    # --- paths ----------------------------------------------------------------

    def dir(self, account_id: str) -> Path:
        return self.settings.accounts_dir / account_id

    def mail_dir(self, account_id: str) -> Path:
        return self.settings.mail_root / account_id

    def notmuch_config(self, account_id: str) -> Path:
        return self.dir(account_id) / "notmuch-config"

    def mbsyncrc(self, account_id: str) -> Path:
        return self.dir(account_id) / "mbsyncrc"

    def attachments(self, account_id: str) -> Path:
        return self.dir(account_id) / "attachments.db"

    def lists_dir(self, account_id: str) -> Path:
        return self.dir(account_id) / "lists"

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

    def new_id(self, email: str, kind: Kind = "imap") -> str:
        """An id for a new account. One added again after its removal gets its
        old id, and with it the mail that was kept."""
        base = slugify(email)
        existing = {a.id for a in self.all()}
        candidate, n = base, 2
        while candidate in existing or self._left_by_another(candidate, email, kind):
            candidate = f"{base[:36]}-{n}"
            n += 1
        return candidate

    def save(
        self,
        account: Account,
        imap_password: str | None = None,
        smtp_password: str | None = None,
        grant: oauth.Grant | None = None,
        token: oauth.Token | None = None,
    ) -> Account:
        """Store the account, and the credential it signs in with.

        A password switches the account to password sign-in and a grant to
        OAuth; the credential it no longer uses is deleted.
        """
        account.validate()
        if grant is not None and imap_password is not None:
            raise AccountError("An account signs in with a password or with OAuth, not both")
        if grant is not None:
            account.auth = "oauth"
        elif imap_password is not None:
            account.auth = "password"
        with self._lock:
            exists = self.get(account.id) is not None
            directory = self.dir(account.id)
            if account.auth == "oauth":
                if grant is None and not oauth.has_grant(directory):
                    raise AccountError("Sign in with Google to use this account")
                if smtp_password:
                    raise AccountError("This account signs in with Google, not a password")
            elif not exists and imap_password is None and not account.local:
                raise AccountError("A password is required for a new account")
            if account.local and (grant is not None or imap_password or smtp_password):
                raise AccountError("A local archive signs in nowhere")
            if grant is not None:
                oauth.save_grant(directory, grant, token)
                for kind in ("imap", "smtp"):
                    self.password_file(account.id, kind).unlink(missing_ok=True)
            if imap_password is not None:
                write_private(self.password_file(account.id, "imap"), imap_password)
                oauth.delete_grant(directory)
            if smtp_password is not None and account.auth == "password":
                if smtp_password:
                    write_private(self.password_file(account.id, "smtp"), smtp_password)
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
            if not exists:
                self._take_over(account)
            self.mail_dir(account.id).mkdir(parents=True, exist_ok=True)
            if account.local:
                for folder in account.roles.values():
                    for sub in ("cur", "new", "tmp"):
                        (self.mail_dir(account.id) / folder / sub).mkdir(
                            parents=True, exist_ok=True
                        )
        return account

    def create_local(self, email: str, name: str = "") -> Account:
        """A new local archive: no server, the six standard folders."""
        account = Account(
            id=self.new_id(email, "local"),
            email=email,
            name=name,
            imap=None,
            provider="local",
            roles=dict(LOCAL_ROLES),
            kind="local",
            save_sent=False,
        )
        if not self.mail_dir(account.id).exists():
            # Nothing in it has a name from 1.5.0 (localstore.Spelling).
            self.store.set_meta(f"names:{account.id}", "1")
        return self.save(account)

    def password(self, account_id: str, kind: Literal["imap", "smtp"] = "imap") -> str:
        path = self.password_file(account_id, kind)
        if kind == "smtp" and not path.exists():
            path = self.password_file(account_id, "imap")
        # A newline at the end of a file written by hand: mbsync drops it too.
        return path.read_text().rstrip("\n")

    def credential(self, account: Account, kind: Literal["imap", "smtp"] = "imap") -> Credential:
        """What to sign in with. For OAuth, an access token refreshed if it is about
        to expire; raises ``oauth.OAuthError`` when that is impossible."""
        if account.auth == "oauth":
            return Bearer(oauth.access_token(self.dir(account.id)))
        return Password(self.password(account.id, kind))

    def record_role(self, account_id: str, role: str, folder: str) -> None:
        """Note the folder a role has on the server from now on, in the stored
        record: the caller's copy of the account may be older than that."""
        with self._lock:
            account = self.get(account_id)
            if account and not account.roles.get(role):
                account.roles[role] = folder
                self.save(account)

    def unfiled(self, account_id: str) -> list[Path]:
        """Messages the server refused to file: Sent copies and imported
        messages, kept as files (metomail.outbox)."""
        from metomail import outbox

        return outbox.unfiled(self.dir(account_id) / "outbox")

    def empty_outbox(self, account_id: str, account: Account | None = None) -> Path | None:
        """Move what never reached the server out of a removed account's
        directory before that goes. Returns where to, if there was anything."""
        from metomail import outbox

        directory = self.dir(account_id) / "outbox"
        if not directory.is_dir():
            return None
        kept = self.settings.data_dir / "unfiled" / f"{account_id}-{time.time_ns()}"
        return kept if outbox.empty_into(directory, account, kept) else None

    def forget(self, account: Account, delete_mail: bool = False) -> None:
        """Remove an account's records, leaving its files for delete(): once
        its sync has stopped, or at the next start."""
        from metomail import outbox

        account_id = account.id
        with self._lock:
            payloads = [op["payload"] for op in self.store.pending_ops(account_id, limit=-1)]
            outbox.write_queue(self.dir(account_id) / "outbox", payloads)
            if self.mail_dir(account_id).is_dir():
                (self.mail_dir(account_id) / self._LEFT_BY).write_text(self._whose(account))
            if delete_mail:
                self.store.forget_imports(account_id)
                self.store.delete_meta(f"names:{account_id}")
            else:
                # With the mail kept, so is what was imported into it, but not
                # what never arrived.
                for payload in payloads:
                    if payload.get("imported"):
                        self.store.forget_imported(account_id, *payload["imported"])
            self.store.execute("DELETE FROM accounts WHERE id = ?", (account_id,))
            self.store.execute("DELETE FROM label_settings WHERE account = ?", (account_id,))
            self.store.execute("DELETE FROM pending_ops WHERE account = ?", (account_id,))
            self.store.delete_meta(f"import:{account_id}")
            self.store.delete_meta(f"partial:{account_id}")
            self.store.delete_meta(f"fetched:{account_id}")
            self.store.delete_meta(f"pace:{account_id}")
            self.store.delete_meta(f"behind:{account_id}")
            self.store.delete_meta(f"validity:{account_id}")

    # Beside kept mail of a removed account: whose it was. An account of
    # another kind must not take it over: an old archive would be uploaded to
    # the server, or a server's mail be changed as an archive's.
    _LEFT_BY = ".metomail-left-by"

    @staticmethod
    def _whose(account: Account) -> str:
        server = [account.imap.host, account.imap.username] if account.imap else []
        return json.dumps([account.kind, account.email.lower(), *server])

    def _left_by_another(self, account_id: str, email: str, kind: Kind) -> bool:
        mail = self.mail_dir(account_id)
        if not mail.exists():
            return False
        try:
            whose = json.loads((mail / self._LEFT_BY).read_text())
            return bool(whose[:2] != [kind, email.lower()])
        except (OSError, ValueError):
            return kind != "imap"  # left by a version that knew only IMAP accounts

    def _take_over(self, account: Account) -> None:
        """A new account gets the mail its removed predecessor left, if any."""
        mail = self.mail_dir(account.id)
        left_by = mail / self._LEFT_BY
        try:
            same = left_by.read_text() == self._whose(account)
        except OSError:
            same = False
        if not same:
            # Gone with the mail, or uploaded to another server.
            self.store.forget_imports(account.id)
        if mail.exists() and not account.local:
            state = {
                "error": "the account was added again, and has not synced yet",
                "folders": None,
            }
            self.store.set_meta(f"partial:{account.id}", json.dumps(state))
            self.store.forget_uploads(account.id)
        left_by.unlink(missing_ok=True)

    def delete(self, account: Account, delete_mail: bool = False) -> Path | None:
        """Remove an account's records and files, and its mail if asked to.
        Returns the directory holding what its server never took, if any."""
        account_id = account.id
        if self.get(account_id):
            self.forget(account, delete_mail)
        kept = self.empty_outbox(account_id, account)
        with self._lock:
            for path, wanted in (
                (self.dir(account_id), True),
                (self.mail_dir(account_id), delete_mail),
            ):
                if wanted and path.exists():
                    # Rename first: whatever still holds a path into the old
                    # tree sees it vanish at once instead of half-deleted (a
                    # token refresh in flight never recreates it: oauth.py).
                    doomed = path.with_name(f".deleting-{path.name}-{time.time_ns()}")
                    os.rename(path, doomed)
                    shutil.rmtree(doomed, ignore_errors=True)
        return kept

    def reorder(self, ids: list[str]) -> None:
        with self.store.transaction() as conn:
            for position, account_id in enumerate(ids):
                conn.execute(
                    "UPDATE accounts SET position = ? WHERE id = ?", (position, account_id)
                )
