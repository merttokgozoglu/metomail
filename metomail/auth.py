"""Single-user authentication: one password, server-side sessions.

metomail is a personal server, so there is one login password. It protects
the web UI; IMAP and SMTP credentials are separate and belong to accounts.

* Passwords are hashed with scrypt (memory-hard, stdlib). Hashes written by
  earlier releases (PBKDF2-SHA256, ``salt:hash``) still verify.
* Sessions live in the store, keyed by a hash of the cookie value, so a leaked
  database does not hand out live sessions and a restart does not log anyone
  out. Each session records a fingerprint of the password it was created
  under; changing the password ends every session at once.
* On first start there is no password. The server prints a one-time setup
  token to its log, and only someone holding it can choose the password, so a
  freshly started instance that is reachable from the network cannot be
  claimed by whoever finds it first.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import math
import secrets
import threading
import time
from collections import defaultdict
from dataclasses import dataclass

from metomail.store import Store

log = logging.getLogger("metomail.auth")

SESSION_COOKIE = "metomail_session"
SESSION_MAX_AGE = 30 * 24 * 3600
MIN_PASSWORD_LENGTH = 8

_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 2**15, 8, 1
_SCRYPT_MAXMEM = 64 * 1024 * 1024


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode(),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        maxmem=_SCRYPT_MAXMEM,
        dklen=32,
    )
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${_b64(salt)}${_b64(digest)}"


def verify_password(password: str, stored: str) -> bool:
    if not stored or not password:
        return False
    try:
        if stored.startswith("scrypt$"):
            _, n, r, p, salt_b64, digest_b64 = stored.split("$")
            expected = base64.b64decode(digest_b64)
            actual = hashlib.scrypt(
                password.encode(),
                salt=base64.b64decode(salt_b64),
                n=int(n),
                r=int(r),
                p=int(p),
                maxmem=_SCRYPT_MAXMEM,
                dklen=len(expected),
            )
            return hmac.compare_digest(actual, expected)
        if ":" in stored:  # legacy PBKDF2-SHA256 "salt:hash", 200k iterations
            salt_hex, hash_hex = stored.split(":", 1)
            actual = hashlib.pbkdf2_hmac(
                "sha256", password.encode(), bytes.fromhex(salt_hex), 200_000
            )
            return hmac.compare_digest(actual, bytes.fromhex(hash_hex))
    except (ValueError, TypeError):
        return False
    return False


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@dataclass
class Session:
    csrf_token: str
    expires: float


class Auth:
    def __init__(self, store: Store, enabled: bool = True):
        self.store = store
        self.enabled = enabled
        self._attempts: dict[str, list[float]] = defaultdict(list)
        # Every counted attempt, from any client: (time, client).
        self._all_attempts: list[tuple[float, str]] = []
        self._attempts_lock = threading.Lock()
        self._hash_slots = threading.BoundedSemaphore(4)
        self._warned = False

    # --- password -----------------------------------------------------------

    @property
    def password_hash(self) -> str:
        return self.store.get_meta("password_hash") or ""

    @property
    def has_password(self) -> bool:
        return bool(self.password_hash)

    def set_password(self, password: str) -> None:
        if len(password) < MIN_PASSWORD_LENGTH:
            raise ValueError(f"Password must be at least {MIN_PASSWORD_LENGTH} characters")
        changing = self.has_password
        self.store.set_meta("password_hash", hash_password(password))
        # Every existing session was minted under the old password, and so
        # was every agent token: a password changed after a break-in must not
        # leave the intruder a token. The first password (setup, also after
        # running without sign-in) changes nothing anyone held.
        self.store.execute("DELETE FROM sessions")
        if changing:
            revoked = self.store.query("SELECT COUNT(*) AS n FROM agent_tokens")[0]["n"]
            self.store.execute("DELETE FROM agent_tokens")
            if revoked:
                log.info("New password: %d agent tokens revoked", revoked)
        self.store.delete_meta("setup_token")

    def check_password(self, password: str) -> bool:
        # scrypt is meant to be slow; a few at a time keep a burst of requests
        # from taking every CPU and worker thread.
        with self._hash_slots:
            return verify_password(password, self.password_hash)

    def _epoch(self) -> str:
        return hashlib.sha256(self.password_hash.encode()).hexdigest()[:16]

    # --- first-run setup ------------------------------------------------------

    def setup_token(self) -> str | None:
        """The one-time token that allows choosing the first password.

        Kept in the store until a password is chosen, so it survives restarts
        (the code in an earlier log line stays valid) and ``metomail
        setup-code`` can print it: whoever can read the data directory could
        set the password with ``metomail set-password`` anyway.
        """
        if self.has_password:
            return None
        token = self.store.get_meta("setup_token")
        if not token:
            token = secrets.token_urlsafe(18)
            self.store.set_meta("setup_token", token)
        return token

    def check_setup_token(self, token: str) -> bool:
        expected = self.setup_token()
        return bool(expected and token and hmac.compare_digest(token, expected))

    # --- sessions -------------------------------------------------------------

    def create_session(self) -> tuple[str, str]:
        token = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(32)
        now = time.time()
        self.store.execute(
            "INSERT INTO sessions (token_hash, csrf_token, created, expires, pw_epoch) "
            "VALUES (?, ?, ?, ?, ?)",
            (_token_hash(token), csrf, now, now + SESSION_MAX_AGE, self._epoch()),
        )
        self.store.execute("DELETE FROM sessions WHERE expires < ?", (now,))
        return token, csrf

    def get_session(self, token: str | None) -> Session | None:
        if not token:
            return None
        rows = self.store.query(
            "SELECT csrf_token, expires, pw_epoch FROM sessions WHERE token_hash = ?",
            (_token_hash(token),),
        )
        if not rows:
            return None
        row = rows[0]
        if row["expires"] < time.time() or row["pw_epoch"] != self._epoch():
            self.destroy_session(token)
            return None
        return Session(csrf_token=row["csrf_token"], expires=row["expires"])

    def destroy_session(self, token: str) -> None:
        self.store.execute("DELETE FROM sessions WHERE token_hash = ?", (_token_hash(token),))

    # --- brute-force protection -----------------------------------------------

    WINDOW = 300
    MAX_FAILURES = 10
    # For all clients together. The address a client is counted under can come
    # from X-Forwarded-For, which a trusted proxy may set, and in the container
    # every direct connection arrives from the trusted Docker gateway: a new
    # forwarded address per guess made the per-client limit unlimited.
    MAX_FAILURES_ALL = 30

    def is_locked_out(self, client: str) -> bool:
        now = time.time()
        with self._attempts_lock:
            recent = [t for t in self._attempts.get(client, []) if now - t < self.WINDOW]
            if recent:
                self._attempts[client] = recent
            else:
                self._attempts.pop(client, None)
            return len(recent) >= self.MAX_FAILURES

    def begin_attempt(self, client: str) -> bool:
        """Count an attempt before it is checked; False when locked out.

        Checking first and recording after the slow hash let parallel guesses
        all pass the check (60 of 60 were evaluated; robustness audit).
        """
        now = time.time()
        with self._attempts_lock:
            recent = [t for t in self._attempts.get(client, []) if now - t < self.WINDOW]
            self._all_attempts = [a for a in self._all_attempts if now - a[0] < self.WINDOW]
            if len(recent) >= self.MAX_FAILURES or len(self._all_attempts) >= self.MAX_FAILURES_ALL:
                if len(self._all_attempts) >= self.MAX_FAILURES_ALL and not self._warned:
                    log.warning(
                        "%d failed sign-ins in %d minutes: signing in is paused for everyone",
                        len(self._all_attempts),
                        self.WINDOW // 60,
                    )
                    self._warned = True
                if recent:
                    self._attempts[client] = recent
                else:  # refused before it counted: keep no entry per guessed address
                    self._attempts.pop(client, None)
                return False
            self._warned = False
            recent.append(now)
            self._attempts[client] = recent
            self._all_attempts.append((now, client))
            self._prune(now)
            return True

    def retry_after(self, client: str) -> int:
        """Seconds until ``client`` may try again (0 when it may now)."""
        now = time.time()
        with self._attempts_lock:
            waits = [0.0]
            mine = sorted(t for t in self._attempts.get(client, []) if now - t < self.WINDOW)
            if len(mine) >= self.MAX_FAILURES:
                waits.append(mine[-self.MAX_FAILURES] + self.WINDOW - now)
            every = sorted(t for t, _ in self._all_attempts if now - t < self.WINDOW)
            if len(every) >= self.MAX_FAILURES_ALL:
                waits.append(every[-self.MAX_FAILURES_ALL] + self.WINDOW - now)
            return math.ceil(max(waits))

    def succeeded(self, client: str) -> None:
        with self._attempts_lock:
            self._attempts.pop(client, None)
            self._all_attempts = [a for a in self._all_attempts if a[1] != client]

    def record_failure(self, client: str) -> None:
        with self._attempts_lock:
            self._attempts[client].append(time.time())
            self._prune(time.time())

    def _prune(self, now: float) -> None:
        if len(self._attempts) > 10_000:
            cutoff = now - self.WINDOW
            for key in [k for k, v in self._attempts.items() if not v or v[-1] < cutoff]:
                del self._attempts[key]
