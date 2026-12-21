"""Access tokens for AI agents, and what each may reach.

An agent (Claude Code, Cursor, Codex, a script) uses metomail through the MCP
endpoint (``/mcp``) or the HTTP API with ``Authorization: Bearer <token>``.
The login password is never handed to it: each agent gets its own token,
limited to what the user ticked when creating it, revocable at once.

* ``read`` (always): search, read conversations, labels and folders.
* ``organize``: archive, label, mark read or unread, star, move to Trash or
  Spam, move to a folder. Never "delete forever".
* ``draft``: save a message in the account's Drafts folder.
* ``send``: send mail as the account, to at most MAX_RECIPIENTS people a
  message and ``agent_recipients_per_hour`` people an hour per token (a
  misled agent cannot mass-mail).
* ``api``: use the HTTP API as well, with the scopes above. Without it a
  token reaches ``/mcp`` only, whose tools never hand out raw messages or
  attachments and send plain text; the HTTP API can do both.

Tokens are random 256-bit values shown once; the store keeps a SHA-256 of
each (a leaked database does not hand out working tokens) and a short prefix
to tell them apart in Settings. They manage nothing: creating, listing and
revoking tokens needs a signed-in session.
"""

from __future__ import annotations

import hashlib
import re
import secrets
import threading
import time
import unicodedata
from collections import deque
from dataclasses import dataclass
from typing import Any

from metomail.store import Store

SCOPES = ("read", "organize", "draft", "send", "api")
GRANTABLE = ("organize", "draft", "send", "api")
EXPIRY_DAYS = (30, 90, 365)
TOKEN_PREFIX = "mm_"  # noqa: S105 - the visible start of every token, not a secret
MAX_TOKENS = 50
MAX_NAME = 64
# last_used is written at most this often per token: a busy agent makes many
# calls a minute, and each would otherwise be a database write.
LAST_USED_EVERY = 60.0

_TOKEN_RE = re.compile(r"^mm_[A-Za-z0-9_-]{43}$")

# What a token may reach in the HTTP API, and the scope each needs. Anything
# not listed (accounts, settings, passwords, tokens themselves, label
# settings) is refused to tokens whatever their scopes.
_ACCOUNT = r"/api/accounts/[^/]+"
ROUTES: tuple[tuple[str, re.Pattern[str], str], ...] = tuple(
    (method, re.compile(f"^{pattern}$"), scope)
    for method, pattern, scope in (
        ("GET", r"/api/accounts", "read"),
        ("GET", r"/api/sync/status", "read"),
        ("GET", _ACCOUNT, "read"),
        ("GET", _ACCOUNT + r"/(threads|snippets|sidebar|addresses|inline|draft)", "read"),
        ("GET", _ACCOUNT + r"/threads/[^/]+", "read"),
        ("GET", _ACCOUNT + r"/message(/(raw|references|attachments|part))?", "read"),
        ("POST", _ACCOUNT + r"/actions", "organize"),
        ("POST", _ACCOUNT + r"/labels/apply", "organize"),
        ("POST", _ACCOUNT + r"/drafts", "draft"),
        ("POST", _ACCOUNT + r"/send", "send"),
    )
)


def route_scope(method: str, path: str) -> str | None:
    """The scope a token needs for this request, or None if tokens may not
    make it at all."""
    method = "GET" if method == "HEAD" else method
    for m, pattern, scope in ROUTES:
        if m == method and pattern.match(path):
            return scope
    return None


class TokenError(ValueError):
    pass


@dataclass(frozen=True)
class AgentToken:
    id: str
    name: str
    prefix: str
    scopes: frozenset[str]
    created: float
    expires: float | None
    last_used: float | None

    def allows(self, scope: str) -> bool:
        return scope in self.scopes

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "prefix": self.prefix,
            "scopes": [s for s in SCOPES if s in self.scopes],
            "created": self.created,
            "last_used": self.last_used,
            "expires": self.expires,
        }


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _clean_name(name: object) -> str:
    if not isinstance(name, str):
        raise TokenError("Give the token a name")
    # One line, no control or format characters (bidi overrides could make a
    # name read as another in the list).
    name = "".join(" " if unicodedata.category(c)[0] in ("C", "Z") else c for c in name)
    name = " ".join(name.split())
    if not name:
        raise TokenError("Give the token a name")
    if len(name) > MAX_NAME:
        raise TokenError(f"Names are at most {MAX_NAME} characters")
    return name


class AgentTokens:
    def __init__(self, store: Store, recipients_per_hour: int = 50):
        self.store = store
        self.sends = SendLimit(recipients_per_hour)

    def create(
        self, name: object, scopes: object, expires_days: object = None
    ) -> tuple[str, AgentToken]:
        """A new token: the secret (shown once) and its record."""
        clean = _clean_name(name)
        if not isinstance(scopes, list) or not all(isinstance(s, str) for s in scopes):
            raise TokenError("Scopes must be a list")
        unknown = sorted(set(scopes) - set(GRANTABLE) - {"read"})
        if unknown:
            raise TokenError(f"Unknown scope: {unknown[0]}")
        if expires_days is not None and (
            isinstance(expires_days, bool) or expires_days not in EXPIRY_DAYS
        ):
            raise TokenError("Tokens expire after 30, 90 or 365 days, or never")
        now = time.time()
        expires = now + 86400 * int(expires_days) if expires_days is not None else None
        granted = frozenset({"read", *scopes})
        secret = TOKEN_PREFIX + secrets.token_urlsafe(32)
        token = AgentToken(
            id=secrets.token_hex(8),
            name=clean,
            prefix=secret[:11],
            scopes=granted,
            created=now,
            expires=expires,
            last_used=None,
        )
        with self.store.transaction() as conn:
            (count,) = conn.execute("SELECT COUNT(*) FROM agent_tokens").fetchone()
            if count >= MAX_TOKENS:
                raise TokenError(f"At most {MAX_TOKENS} tokens; revoke one first")
            conn.execute(
                "INSERT INTO agent_tokens "
                "(id, name, token_hash, prefix, scopes, created, expires, last_used) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, NULL)",
                (
                    token.id,
                    token.name,
                    _hash(secret),
                    token.prefix,
                    ",".join(s for s in SCOPES if s in granted),
                    now,
                    expires,
                ),
            )
        return secret, token

    def all(self) -> list[AgentToken]:
        rows = self.store.query(
            "SELECT id, name, prefix, scopes, created, expires, last_used "
            "FROM agent_tokens ORDER BY created"
        )
        return [_row(r) for r in rows]

    def revoke(self, token_id: str) -> bool:
        # The row count itself: Store.execute answers lastrowid when it has one,
        # which a DELETE leaves at the last insert's.
        with self.store.transaction() as conn:
            return conn.execute("DELETE FROM agent_tokens WHERE id = ?", (token_id,)).rowcount > 0

    def verify(self, secret: str | None) -> AgentToken | None:
        """The live token for ``secret``, or None (unknown, malformed, expired)."""
        if not secret or not _TOKEN_RE.match(secret):
            return None
        rows = self.store.query(
            "SELECT id, name, prefix, scopes, created, expires, last_used "
            "FROM agent_tokens WHERE token_hash = ?",
            (_hash(secret),),
        )
        if not rows:
            return None
        token = _row(rows[0])
        now = time.time()
        if token.expires is not None and token.expires <= now:
            return None
        if token.last_used is None or now - token.last_used >= LAST_USED_EVERY:
            self.store.execute(
                "UPDATE agent_tokens SET last_used = ? WHERE id = ?", (now, token.id)
            )
        return token


def _row(r: Any) -> AgentToken:
    return AgentToken(
        id=r["id"],
        name=r["name"],
        prefix=r["prefix"],
        scopes=frozenset(s for s in r["scopes"].split(",") if s in SCOPES),
        created=r["created"],
        expires=r["expires"],
        last_used=r["last_used"],
    )


MAX_RECIPIENTS = 20  # people one message from an agent may go to


class Charge:
    """One message's recipients counted against a token's hour."""

    __slots__ = ("at", "count")

    def __init__(self, at: float, count: int):
        self.at, self.count = at, count


class SendLimit:
    """People each token may send to in an hour: a sliding window of
    recipients, not messages, since one message with a long Bcc would
    otherwise count as one. Kept in memory: a restart starts it afresh, which
    no agent can cause."""

    WINDOW = 3600.0

    def __init__(self, per_hour: int):
        self.per_hour = max(0, per_hour)
        self._sent: dict[str, deque[Charge]] = {}
        self._lock = threading.Lock()

    def take(self, token_id: str, count: int) -> tuple[int, Charge | None]:
        """Charge ``count`` recipients to ``token_id``: (0, the charge) when the
        message may go, otherwise (seconds until it may, None), nothing charged."""
        now = time.monotonic()
        with self._lock:
            sent = self._sent.setdefault(token_id, deque())
            while sent and now - sent[0].at >= self.WINDOW:
                sent.popleft()
            over = sum(c.count for c in sent) + count - self.per_hour
            if over > 0:
                freed = 0
                for c in sent:
                    freed += c.count
                    if freed >= over:
                        return max(1, int(self.WINDOW - (now - c.at)) + 1), None
                return int(self.WINDOW), None  # more than an hour allows at all
            charge = Charge(now, count)
            sent.append(charge)
            return 0, charge

    def give_back(self, token_id: str, charge: Charge) -> None:
        """A charged message that certainly did not leave: that charge, and no
        other, is taken off."""
        with self._lock:
            sent = self._sent.get(token_id)
            if sent and charge in sent:
                sent.remove(charge)


def bearer(authorization: str | None) -> str | None:
    """The token in an ``Authorization: Bearer`` header, if there is one."""
    if not authorization:
        return None
    scheme, _, value = authorization.strip().partition(" ")
    if scheme.lower() != "bearer":
        return None
    return value.strip() or None
