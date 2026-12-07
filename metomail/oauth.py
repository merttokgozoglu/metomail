"""OAuth 2.0 sign-in for mail accounts (Gmail over IMAP and SMTP, XOAUTH2).

metomail does not ship an OAuth client: whoever runs the server creates a
"Desktop app" client in their own Google Cloud project (docs/oauth.md) and
enters it in Settings, or sets ``METOMAIL_GOOGLE_CLIENT_ID`` and
``METOMAIL_GOOGLE_CLIENT_SECRET``, which take precedence.

Files, all mode 0600 and never returned by the API::

    <data>/oauth/google.json               the server's client, unless set by env
    <data>/accounts/<id>/oauth.json        the account's grant: refresh token and
                                           the client it was issued to
    <data>/accounts/<id>/oauth-token.json  the current access token and its expiry

A grant keeps a copy of its client because a refresh token only works with
the client that obtained it: replacing the server's client must not break
accounts that are already signed in.

Consent is the authorization code flow with PKCE (S256). Desktop clients may
only redirect to a loopback address, so when the UI itself is open on
localhost (directly, or through an SSH tunnel) Google sends the browser
straight back to it. Behind a reverse proxy or on a LAN address the browser
ends on an unreachable loopback page instead, and the person pastes that
page's address into metomail; without the PKCE verifier, which never leaves
this server, the code in it is useless to anyone else.

Access tokens last an hour. ``access_token`` refreshes one that has less than
``REFRESH_MARGIN`` seconds left, under a file lock, so the sync worker and
mbsync's ``PassCmd`` (``metomail oauth-token``) never refresh at the same time.
"""

from __future__ import annotations

import base64
import contextlib
import fcntl
import hashlib
import json
import logging
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol

from metomail.credentials import write_private

log = logging.getLogger("metomail.oauth")

REFRESH_MARGIN = 300  # seconds of validity an access token must have left
HTTP_TIMEOUT = 20
GRANT_FILE = "oauth.json"
TOKEN_FILE = "oauth-token.json"  # noqa: S105 (a file name)
LOCK_FILE = ".oauth.lock"
MAIL_SCOPE = "https://mail.google.com/"

# Where the browser is sent when the UI is not on a loopback address: an
# unremarkable high port where nothing should listen, so the browser shows its
# "connection refused" page with the address (and the code) still in the
# address bar, for the person to copy. Measured in Chromium, 2026-12-07; port 1
# looked tempting, but browsers refuse blocked ports before navigating at all.
# Should something listen there after all, the code is useless to it without
# the PKCE verifier, which never leaves this server.
PASTE_REDIRECT = "http://127.0.0.1:41771/"
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}

_CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9._\-]{8,255}$")
_SECRET_RE = re.compile(r"^[\x21-\x7e]{1,255}$")


class OAuthError(Exception):
    """A failure with a message fit to show the user."""

    def __init__(self, message: str, kind: str = "error"):
        super().__init__(message)
        self.kind = kind  # auth | network | config | input | error


# The same values as accounts.Security (which imports this module).
_Security = Literal["ssl", "starttls", "none"]


class Endpoint(Protocol):
    """What check_server needs of an accounts.Server (read-only)."""

    @property
    def host(self) -> str: ...

    @property
    def security(self) -> str: ...


@dataclass(frozen=True)
class Provider:
    id: str
    name: str
    auth_uri: str
    token_uri: str
    scope: str
    imap: tuple[str, int, _Security]
    smtp: tuple[str, int, _Security]
    env_prefix: str


GOOGLE = Provider(
    id="google",
    name="Google",
    auth_uri="https://accounts.google.com/o/oauth2/v2/auth",
    token_uri="https://oauth2.googleapis.com/token",  # noqa: S106 (an endpoint)
    # openid + email name the Google account that consented, so a sign-in
    # with the wrong account is refused instead of syncing another mailbox.
    scope=f"{MAIL_SCOPE} openid email",
    imap=("imap.gmail.com", 993, "ssl"),
    smtp=("smtp.gmail.com", 465, "ssl"),
    env_prefix="METOMAIL_GOOGLE",
)
PROVIDERS: dict[str, Provider] = {"google": GOOGLE}


def provider(provider_id: str) -> Provider:
    try:
        return PROVIDERS[provider_id]
    except KeyError:
        raise OAuthError(f"Unknown sign-in provider {provider_id!r}", "input") from None


def check_server(server: Endpoint, kind: str, provider_id: str = "google") -> None:
    """Refuse to send a token anywhere but the provider's own server, encrypted.

    A Google access token opens the whole mailbox; a relay or a mistyped host
    must never see one.
    """
    prov = provider(provider_id)
    host, _, security = prov.imap if kind == "imap" else prov.smtp
    what = "incoming (IMAP)" if kind == "imap" else "outgoing (SMTP)"
    if str(server.host).lower() != host.lower():
        raise OAuthError(
            f"{prov.name} sign-in only works with {prov.name}'s own servers, but this "
            f"account's {what} server is {server.host}. Keep the app password, or change "
            f"the server to {host} first.",
            "config",
        )
    if server.security == "none" and security != "none":
        raise OAuthError(f"{prov.name} sign-in needs an encrypted connection to {host}", "config")


# --- the server's OAuth client -------------------------------------------------


@dataclass(frozen=True)
class Client:
    client_id: str
    client_secret: str = field(repr=False)
    source: str = "file"  # file | env


def client_file(data_dir: Path, provider_id: str = "google") -> Path:
    return data_dir / "oauth" / f"{provider_id}.json"


def load_client(data_dir: Path, provider_id: str = "google") -> Client | None:
    prov = provider(provider_id)
    env_id = os.environ.get(f"{prov.env_prefix}_CLIENT_ID", "").strip()
    if env_id:
        secret = os.environ.get(f"{prov.env_prefix}_CLIENT_SECRET", "").strip()
        return Client(env_id, secret, "env")
    try:
        data = json.loads(client_file(data_dir, provider_id).read_text())
        return Client(str(data["client_id"]), str(data.get("client_secret", "")), "file")
    except (OSError, ValueError, KeyError, TypeError):
        return None


def save_client(
    data_dir: Path, client_id: str, client_secret: str, provider_id: str = "google"
) -> Client:
    client_id, client_secret = client_id.strip(), client_secret.strip()
    if not _CLIENT_ID_RE.match(client_id):
        raise OAuthError("That does not look like an OAuth client ID", "input")
    if not _SECRET_RE.match(client_secret):
        raise OAuthError("Enter the client secret (one line, no spaces)", "input")
    path = client_file(data_dir, provider_id)
    write_private(path, json.dumps({"client_id": client_id, "client_secret": client_secret}))
    with contextlib.suppress(OSError):
        os.chmod(path.parent, 0o700)
    return Client(client_id, client_secret, "file")


def delete_client(data_dir: Path, provider_id: str = "google") -> None:
    client_file(data_dir, provider_id).unlink(missing_ok=True)


# --- tokens and grants -----------------------------------------------------------


@dataclass(frozen=True)
class Token:
    access_token: str = field(repr=False)
    expires_at: float = 0.0

    def fresh(self, margin: float = REFRESH_MARGIN, now: float | None = None) -> bool:
        return self.expires_at - (time.time() if now is None else now) > margin


@dataclass(frozen=True)
class Grant:
    """A refresh token, and everything needed to use it."""

    provider: str
    client_id: str
    client_secret: str = field(repr=False)
    token_uri: str = ""
    refresh_token: str = field(repr=False, default="")
    email: str = ""  # the account that consented
    scope: str = ""

    def to_json(self) -> str:
        return json.dumps(
            {
                "provider": self.provider,
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "token_uri": self.token_uri,
                "refresh_token": self.refresh_token,
                "email": self.email,
                "scope": self.scope,
            }
        )


def has_grant(account_dir: Path) -> bool:
    return (account_dir / GRANT_FILE).is_file()


def load_grant(account_dir: Path) -> Grant:
    try:
        data = json.loads((account_dir / GRANT_FILE).read_text())
        return Grant(
            provider=str(data["provider"]),
            client_id=str(data["client_id"]),
            client_secret=str(data.get("client_secret", "")),
            token_uri=str(data["token_uri"]),
            refresh_token=str(data["refresh_token"]),
            email=str(data.get("email", "")),
            scope=str(data.get("scope", "")),
        )
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise OAuthError(
            "This account has no usable Google sign-in. Sign in with Google again "
            "in Settings → Accounts.",
            "auth",
        ) from exc


def save_grant(account_dir: Path, grant: Grant, token: Token | None = None) -> None:
    account_dir.mkdir(parents=True, exist_ok=True)
    with locked(account_dir):
        write_private(account_dir / GRANT_FILE, grant.to_json())
        if token is not None:
            _write_token(account_dir, token)
        else:
            (account_dir / TOKEN_FILE).unlink(missing_ok=True)


def delete_grant(account_dir: Path) -> None:
    """Forget the grant, after any refresh in flight has finished. The lock file
    stays: unlinking it would let the next locker skip the current holder."""
    if not account_dir.is_dir():
        return
    with locked(account_dir):
        for name in (GRANT_FILE, TOKEN_FILE):
            (account_dir / name).unlink(missing_ok=True)


def _read_token(account_dir: Path) -> Token | None:
    try:
        data = json.loads((account_dir / TOKEN_FILE).read_text())
        return Token(str(data["access_token"]), float(data["expires_at"]))
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _write_token(account_dir: Path, token: Token) -> None:
    # Never recreate the directory: the account may have been removed while
    # Google answered, and its secrets must not come back.
    write_private(
        account_dir / TOKEN_FILE,
        json.dumps({"access_token": token.access_token, "expires_at": token.expires_at}),
        create_parent=False,
    )


@contextlib.contextmanager
def locked(account_dir: Path) -> Iterator[None]:
    """The account's OAuth lock, shared by threads and processes (flock)."""
    try:
        fd = os.open(account_dir / LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
    except FileNotFoundError:
        raise OAuthError("This account has been removed", "auth") from None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def access_token(
    account_dir: Path,
    margin: float = REFRESH_MARGIN,
    clock: Callable[[], float] = time.time,
) -> str:
    """A valid access token for the account, refreshed first if it is about to expire."""
    cached = _read_token(account_dir)
    if cached and cached.fresh(margin, clock()):
        return cached.access_token
    with locked(account_dir):
        # Another process may have refreshed while this one waited for the lock.
        cached = _read_token(account_dir)
        if cached and cached.fresh(margin, clock()):
            return cached.access_token
        grant = load_grant(account_dir)
        data = _post(
            grant.token_uri,
            {
                "grant_type": "refresh_token",
                "refresh_token": grant.refresh_token,
                "client_id": grant.client_id,
                "client_secret": grant.client_secret,
            },
            refreshing=True,
        )
        token = _token_from(data, clock())
        rotated = str(data.get("refresh_token") or "")
        try:
            if rotated and rotated != grant.refresh_token:
                write_private(
                    account_dir / GRANT_FILE,
                    Grant(**{**grant.__dict__, "refresh_token": rotated}).to_json(),
                    create_parent=False,
                )
            _write_token(account_dir, token)
        except FileNotFoundError:
            raise OAuthError("This account has been removed", "auth") from None
        log.info("Refreshed the access token for %s", account_dir.name)
        return token.access_token


def _token_from(data: dict[str, Any], now: float) -> Token:
    access = data.get("access_token")
    if not isinstance(access, str) or not access:
        raise OAuthError("Google's answer contained no access token", "error")
    try:
        lifetime = float(data.get("expires_in", 3600))
    except (TypeError, ValueError):
        lifetime = 3600.0
    return Token(access, now + max(0.0, lifetime))


# --- HTTP ---------------------------------------------------------------------------

_AUTH_ERRORS = {"invalid_grant", "invalid_client", "unauthorized_client", "access_denied"}


def _post(url: str, form: dict[str, str], refreshing: bool = False) -> dict[str, Any]:
    body = urllib.parse.urlencode({k: v for k, v in form.items() if v}).encode()
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as resp:
            data = json.loads(resp.read(1_000_000) or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            err = json.loads(exc.read(100_000) or b"{}")
        except ValueError:
            err = {}
        code = str(err.get("error", "")) if isinstance(err, dict) else ""
        detail = str(err.get("error_description", "")) if isinstance(err, dict) else ""
        if exc.code >= 500:
            raise OAuthError(
                f"Google's sign-in service failed (HTTP {exc.code})", "network"
            ) from exc
        if code in _AUTH_ERRORS or exc.code == 401:
            if refreshing and code == "invalid_client":
                raise OAuthError(
                    "Google no longer recognises the OAuth client this account signed in "
                    "with. Sign in with Google again in Settings → Accounts.",
                    "auth",
                ) from exc
            if refreshing:
                raise OAuthError(
                    "Google no longer accepts metomail's sign-in for this account (it was "
                    "revoked, expired, or the Google password changed). Sign in with Google "
                    "again in Settings → Accounts.",
                    "auth",
                ) from exc
            raise OAuthError(_describe(code, detail), "auth") from exc
        raise OAuthError(_describe(code or f"HTTP {exc.code}", detail), "error") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise OAuthError(f"Cannot reach Google's sign-in service: {reason}", "network") from exc
    except ValueError as exc:
        raise OAuthError("Google's sign-in service sent an unreadable answer", "error") from exc
    if not isinstance(data, dict):
        raise OAuthError("Google's sign-in service sent an unreadable answer", "error")
    return data


def _describe(code: str, detail: str) -> str:
    known = {
        "invalid_client": "Google does not recognise the OAuth client ID or secret",
        "unauthorized_client": "This OAuth client may not be used this way; it must be a "
        "Desktop app client",
        "invalid_grant": "Google refused the sign-in code (it expired or was already used); "
        "start again",
        "access_denied": "Access was not granted",
    }
    text = known.get(code) or f"Google refused the sign-in ({code})"
    detail = " ".join(detail.split())[:200]
    return f"{text}: {detail}" if detail and code not in known else text


def _id_token_email(id_token: object) -> str:
    """The email claim of an ID token received straight from Google's token endpoint.

    The token came over TLS from the issuer in answer to our own request, so its
    signature need not be checked (OpenID Connect Core §3.1.3.7).
    """
    if not isinstance(id_token, str) or id_token.count(".") != 2:
        return ""
    payload = id_token.split(".")[1]
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (ValueError, TypeError):
        return ""
    if not isinstance(claims, dict) or claims.get("email_verified") is False:
        return ""
    email = claims.get("email")
    return email.strip() if isinstance(email, str) else ""


# --- consent ---------------------------------------------------------------------------


def redirect_for(origin: str) -> tuple[str, str]:
    """The redirect URI for a UI opened at ``origin``, and how the code comes back:
    ``redirect`` (the browser returns to the UI) or ``paste``."""
    try:
        parts = urllib.parse.urlsplit(origin.strip())
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:
        return PASTE_REDIRECT, "paste"
    if parts.scheme == "http" and host in LOOPBACK_HOSTS:
        netloc = f"[{host}]" if ":" in host else host
        return f"http://{netloc}{f':{port}' if port else ''}/", "redirect"
    return PASTE_REDIRECT, "paste"


@dataclass
class Pending:
    provider: str
    client: Client
    state: str
    verifier: str = field(repr=False)
    redirect_uri: str
    mode: str
    email: str
    name: str = ""
    account_id: str | None = None
    created: float = field(default_factory=time.monotonic)

    def authorization_url(self) -> str:
        prov = provider(self.provider)
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(self.verifier.encode()).digest())
            .decode()
            .rstrip("=")
        )
        params = {
            "response_type": "code",
            "client_id": self.client.client_id,
            "redirect_uri": self.redirect_uri,
            "scope": prov.scope,
            "state": self.state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            # A refresh token is only issued on offline access, and reliably
            # only when consent is shown again.
            "access_type": "offline",
            "prompt": "consent",
            "login_hint": self.email,
        }
        return f"{prov.auth_uri}?{urllib.parse.urlencode(params)}"


@dataclass
class Result:
    grant: Grant
    token: Token
    pending: Pending


class Flows:
    """Sign-ins in progress, kept in memory: a restart just means starting again."""

    TTL = 15 * 60
    MAX = 32

    def __init__(self) -> None:
        self._pending: dict[str, Pending] = {}
        self._lock = threading.Lock()

    def begin(
        self,
        provider_id: str,
        client: Client,
        email: str,
        origin: str,
        name: str = "",
        account_id: str | None = None,
    ) -> Pending:
        redirect_uri, mode = redirect_for(origin)
        pending = Pending(
            provider=provider_id,
            client=client,
            state=secrets.token_urlsafe(24),
            verifier=secrets.token_urlsafe(64),
            redirect_uri=redirect_uri,
            mode=mode,
            email=email,
            name=name,
            account_id=account_id,
        )
        with self._lock:
            self._expire()
            while len(self._pending) >= self.MAX:
                self._pending.pop(next(iter(self._pending)))
            self._pending[pending.state] = pending
        return pending

    def take(self, state: str) -> Pending:
        """The sign-in ``state`` belongs to; each can be completed once."""
        with self._lock:
            self._expire()
            pending = self._pending.pop(state, None) if state else None
        if pending is None:
            raise OAuthError(
                "This sign-in has expired or was already used. Start it again.", "input"
            )
        return pending

    def _expire(self) -> None:
        cutoff = time.monotonic() - self.TTL
        for key in [k for k, p in self._pending.items() if p.created < cutoff]:
            del self._pending[key]


def parse_return(url: str) -> dict[str, str]:
    """``state``, ``code`` and ``error`` from the address Google sent the browser to."""
    try:
        query = urllib.parse.urlsplit(url.strip()).query
        values = urllib.parse.parse_qs(query, max_num_fields=40)
    except ValueError:
        return {}
    return {k: values[k][0] for k in ("state", "code", "error") if values.get(k)}


def exchange(pending: Pending, code: str) -> Result:
    """Trade an authorization code for tokens, checking what was granted."""
    prov = provider(pending.provider)
    started = time.time()
    data = _post(
        prov.token_uri,
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": pending.redirect_uri,
            "client_id": pending.client.client_id,
            "client_secret": pending.client.client_secret,
            "code_verifier": pending.verifier,
        },
    )
    granted = str(data.get("scope", "")).split()
    if granted and MAIL_SCOPE not in granted:
        raise OAuthError(
            "Google did not grant access to Gmail. Start again and tick the box that "
            "lets metomail read, compose, send and delete your email.",
            "auth",
        )
    refresh = data.get("refresh_token")
    if not isinstance(refresh, str) or not refresh:
        raise OAuthError(
            "Google did not issue a refresh token. Remove metomail's access in your Google "
            "Account (Security → Third-party access) and sign in again.",
            "auth",
        )
    email = _id_token_email(data.get("id_token"))
    if not email:
        raise OAuthError("Google did not say which account signed in", "auth")
    token = _token_from(data, started)
    grant = Grant(
        provider=prov.id,
        client_id=pending.client.client_id,
        client_secret=pending.client.client_secret,
        token_uri=prov.token_uri,
        refresh_token=refresh,
        email=email,
        scope=" ".join(granted) or prov.scope,
    )
    return Result(grant, token, pending)


# --- PassCmd ------------------------------------------------------------------------


def print_token(account_dir: str) -> int:
    """``metomail oauth-token <dir>``: mbsync's PassCmd. The token goes to stdout only."""
    import sys

    try:
        token = access_token(Path(account_dir))
    except OAuthError as exc:
        print(f"metomail: {exc}", file=sys.stderr)
        return 2 if exc.kind == "auth" else 1
    sys.stdout.write(token + "\n")
    return 0
