"""OAuth: token refresh and expiry, PKCE, grants on disk, the PassCmd."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import stat
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path

import pytest

from metomail import oauth
from metomail.credentials import Bearer, Password, xoauth2
from tests.fake_google import FakeGoogle


def _grant(google: FakeGoogle, refresh: str = "rt-1") -> oauth.Grant:
    google.refresh_tokens.add(refresh)
    return oauth.Grant(
        provider="google",
        client_id="client-123.apps.googleusercontent.com",
        client_secret="client-secret-xyz",
        token_uri=google.url,
        refresh_token=refresh,
        email="me@gmail.com",
    )


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


# --- refresh and expiry ----------------------------------------------------------------


def test_a_fresh_token_is_used_without_asking_google(tmp_path: Path, google: FakeGoogle) -> None:
    oauth.save_grant(tmp_path, _grant(google), oauth.Token("cached", time.time() + 3000))
    assert oauth.access_token(tmp_path) == "cached"
    assert google.requests == []


def test_a_token_about_to_expire_is_refreshed_first(tmp_path: Path, google: FakeGoogle) -> None:
    now = 1_000_000.0
    oauth.save_grant(tmp_path, _grant(google), oauth.Token("old", now + 200))  # < margin
    google.access_token, google.expires_in = "new", 3599
    assert oauth.access_token(tmp_path, clock=lambda: now) == "new"
    (sent,) = google.requests
    assert sent == {
        "grant_type": "refresh_token",
        "refresh_token": "rt-1",
        "client_id": "client-123.apps.googleusercontent.com",
        "client_secret": "client-secret-xyz",
    }
    cached = json.loads((tmp_path / oauth.TOKEN_FILE).read_text())
    assert cached == {"access_token": "new", "expires_at": now + 3599}
    # Cached until it is about to expire again.
    assert oauth.access_token(tmp_path, clock=lambda: now + 3599 - 301) == "new"
    assert len(google.requests) == 1
    assert oauth.access_token(tmp_path, clock=lambda: now + 3599 - 299) == "new"
    assert len(google.requests) == 2


def test_an_expired_token_is_refreshed(tmp_path: Path, google: FakeGoogle) -> None:
    oauth.save_grant(tmp_path, _grant(google), oauth.Token("old", time.time() - 10))
    google.access_token = "fresh"
    assert oauth.access_token(tmp_path) == "fresh"


def test_a_missing_token_cache_is_refreshed(tmp_path: Path, google: FakeGoogle) -> None:
    oauth.save_grant(tmp_path, _grant(google))
    assert not (tmp_path / oauth.TOKEN_FILE).exists()
    assert oauth.access_token(tmp_path) == "at-1"


def test_a_rotated_refresh_token_is_kept(tmp_path: Path, google: FakeGoogle) -> None:
    oauth.save_grant(tmp_path, _grant(google))
    google.rotate_to = "rt-2"
    oauth.access_token(tmp_path)
    assert oauth.load_grant(tmp_path).refresh_token == "rt-2"
    assert _mode(tmp_path / oauth.GRANT_FILE) == 0o600


def test_a_revoked_grant_is_an_auth_error(tmp_path: Path, google: FakeGoogle) -> None:
    oauth.save_grant(tmp_path, _grant(google), oauth.Token("old", time.time() - 10))
    google.refresh_tokens.clear()  # revoked in the Google Account
    with pytest.raises(oauth.OAuthError) as err:
        oauth.access_token(tmp_path)
    assert err.value.kind == "auth"
    assert "Sign in with Google again" in str(err.value)
    assert "rt-1" not in str(err.value)


def test_a_deleted_client_is_an_auth_error(tmp_path: Path, google: FakeGoogle) -> None:
    oauth.save_grant(tmp_path, _grant(google))
    google.fail = (
        401,
        {"error": "invalid_client", "error_description": "The OAuth client was deleted."},
    )
    with pytest.raises(oauth.OAuthError) as err:
        oauth.access_token(tmp_path)
    assert err.value.kind == "auth"
    assert "client" in str(err.value)


@pytest.mark.parametrize("status", [500, 503])
def test_google_failing_is_a_network_error(tmp_path: Path, google: FakeGoogle, status: int) -> None:
    oauth.save_grant(tmp_path, _grant(google))
    google.fail = (status, {"error": "backendError"})
    with pytest.raises(oauth.OAuthError) as err:
        oauth.access_token(tmp_path)
    assert err.value.kind == "network"


def test_google_unreachable_is_a_network_error(tmp_path: Path, google: FakeGoogle) -> None:
    grant = _grant(google)
    google.close()
    oauth.save_grant(tmp_path, grant)
    with pytest.raises(oauth.OAuthError) as err:
        oauth.access_token(tmp_path)
    assert err.value.kind == "network"


def test_no_grant_is_an_auth_error(tmp_path: Path) -> None:
    with pytest.raises(oauth.OAuthError) as err:
        oauth.access_token(tmp_path)
    assert err.value.kind == "auth"


def test_concurrent_callers_refresh_once(tmp_path: Path, google: FakeGoogle) -> None:
    oauth.save_grant(tmp_path, _grant(google), oauth.Token("old", time.time() - 10))
    google.delay = 0.3
    results: list[str] = []
    threads = [
        threading.Thread(target=lambda: results.append(oauth.access_token(tmp_path)))
        for _ in range(4)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results == ["at-1"] * 4
    assert len(google.requests) == 1


def test_grant_files_are_private(tmp_path: Path, google: FakeGoogle) -> None:
    oauth.save_grant(tmp_path, _grant(google), oauth.Token("t", time.time() + 3000))
    assert _mode(tmp_path / oauth.GRANT_FILE) == 0o600
    assert _mode(tmp_path / oauth.TOKEN_FILE) == 0o600
    oauth.delete_grant(tmp_path)
    assert not oauth.has_grant(tmp_path)
    assert not (tmp_path / oauth.TOKEN_FILE).exists()


def test_secrets_stay_out_of_repr(google: FakeGoogle) -> None:
    grant = _grant(google)
    shown = " ".join(
        repr(x)
        for x in (
            grant,
            oauth.Token("access-secret", 1.0),
            oauth.Client("cid-123456", "client-secret-xyz"),
            Bearer("access-secret"),
            Password("hunter2"),
        )
    )
    for secret in ("rt-1", "client-secret-xyz", "access-secret", "hunter2"):
        assert secret not in shown


# --- the PassCmd ---------------------------------------------------------------------


def test_oauth_token_command_prints_a_fresh_token_and_nothing_else(
    tmp_path: Path, google: FakeGoogle
) -> None:
    oauth.save_grant(tmp_path, _grant(google), oauth.Token("old", time.time() - 10))
    google.access_token = "from-the-command"
    root = Path(oauth.__file__).resolve().parents[1]
    env = {**os.environ, "PYTHONPATH": str(root)}
    out = subprocess.run(
        [sys.executable, "-m", "metomail", "oauth-token", str(tmp_path)],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout == "from-the-command\n"
    assert out.stderr == ""
    google.refresh_tokens.clear()
    (tmp_path / oauth.TOKEN_FILE).unlink()
    out = subprocess.run(
        [sys.executable, "-m", "metomail", "oauth-token", str(tmp_path)],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )
    assert out.returncode == 2
    assert out.stdout == ""
    assert "Sign in with Google again" in out.stderr


# --- consent --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("origin", "redirect", "mode"),
    [
        ("http://localhost:19700", "http://localhost:19700/", "redirect"),
        ("http://127.0.0.1:9700", "http://127.0.0.1:9700/", "redirect"),
        ("http://[::1]:9700", "http://[::1]:9700/", "redirect"),
        ("http://localhost", "http://localhost/", "redirect"),
        ("https://mail.example.com", oauth.PASTE_REDIRECT, "paste"),
        ("http://192.168.1.10:9700", oauth.PASTE_REDIRECT, "paste"),
        ("https://localhost:9700", oauth.PASTE_REDIRECT, "paste"),  # Google wants http here
        ("http://localhost.evil.test", oauth.PASTE_REDIRECT, "paste"),
        ("", oauth.PASTE_REDIRECT, "paste"),
        ("http://[::1", oauth.PASTE_REDIRECT, "paste"),
    ],
)
def test_redirect_follows_where_the_ui_is_open(origin: str, redirect: str, mode: str) -> None:
    assert oauth.redirect_for(origin) == (redirect, mode)


def test_authorization_url_asks_for_offline_access_with_pkce() -> None:
    flows = oauth.Flows()
    pending = flows.begin(
        "google", oauth.Client("cid-123456", "s"), "me@gmail.com", "http://localhost:9700"
    )
    url = urllib.parse.urlsplit(pending.authorization_url())
    assert f"{url.scheme}://{url.netloc}{url.path}" == oauth.GOOGLE.auth_uri
    q = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
    digest = hashlib.sha256(pending.verifier.encode()).digest()
    assert q["code_challenge"] == base64.urlsafe_b64encode(digest).decode().rstrip("=")
    assert q["code_challenge_method"] == "S256"
    assert q["state"] == pending.state
    assert q["redirect_uri"] == "http://localhost:9700/"
    assert q["access_type"] == "offline" and q["prompt"] == "consent"
    assert q["login_hint"] == "me@gmail.com"
    assert "https://mail.google.com/" in q["scope"].split()
    assert "client_secret" not in q and pending.verifier not in pending.authorization_url()


def test_a_sign_in_completes_once() -> None:
    flows = oauth.Flows()
    pending = flows.begin("google", oauth.Client("cid-123456", "s"), "a@gmail.com", "")
    assert flows.take(pending.state) is pending
    with pytest.raises(oauth.OAuthError):
        flows.take(pending.state)
    with pytest.raises(oauth.OAuthError):
        flows.take("")


def test_unfinished_sign_ins_expire(monkeypatch: pytest.MonkeyPatch) -> None:
    flows = oauth.Flows()
    pending = flows.begin("google", oauth.Client("cid-123456", "s"), "a@gmail.com", "")
    pending.created -= oauth.Flows.TTL + 1
    with pytest.raises(oauth.OAuthError):
        flows.take(pending.state)


def test_parse_return_reads_the_pasted_address() -> None:
    url = "http://127.0.0.1:41771/?state=abc&code=4/0AQ-x&scope=https://mail.google.com/"
    assert oauth.parse_return(url) == {"state": "abc", "code": "4/0AQ-x"}
    assert oauth.parse_return("  http://127.0.0.1:41771/?error=access_denied&state=s ") == {
        "state": "s",
        "error": "access_denied",
    }
    assert oauth.parse_return("not a url") == {}


def _exchange(google: FakeGoogle, email: str = "me@gmail.com") -> oauth.Result:
    flows = oauth.Flows()
    pending = flows.begin("google", oauth.Client("cid-123456", "sec"), email, "http://localhost")
    code = google.approve(pending.authorization_url(), email)
    return oauth.exchange(pending, code)


def test_exchange_sends_the_verifier_and_keeps_the_client(google: FakeGoogle) -> None:
    result = _exchange(google)
    (sent,) = google.requests
    assert sent["grant_type"] == "authorization_code"
    assert sent["redirect_uri"] == "http://localhost/"
    assert sent["code_verifier"] == result.pending.verifier
    assert result.grant.email == "me@gmail.com"
    assert result.grant.refresh_token == "rt-1"
    assert (result.grant.client_id, result.grant.client_secret) == ("cid-123456", "sec")
    assert result.token.access_token == "at-1" and result.token.fresh()


def test_exchange_without_refresh_token_fails(google: FakeGoogle) -> None:
    google.issue_refresh = ""
    with pytest.raises(oauth.OAuthError, match="refresh token"):
        _exchange(google)


def test_exchange_without_gmail_scope_fails(google: FakeGoogle) -> None:
    google.scope = "openid email"  # the person unticked Gmail on the consent page
    with pytest.raises(oauth.OAuthError, match="did not grant access to Gmail"):
        _exchange(google)


def test_exchange_without_verified_email_fails(google: FakeGoogle) -> None:
    google.email_verified = False
    with pytest.raises(oauth.OAuthError, match="which account"):
        _exchange(google)


def test_a_bad_code_is_refused(google: FakeGoogle) -> None:
    flows = oauth.Flows()
    pending = flows.begin("google", oauth.Client("cid-123456", "s"), "a@gmail.com", "")
    with pytest.raises(oauth.OAuthError) as err:
        oauth.exchange(pending, "made-up")
    assert err.value.kind == "auth"


# --- the server's client -----------------------------------------------------------------


def test_client_file_is_private_and_env_wins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("METOMAIL_GOOGLE_CLIENT_ID", raising=False)
    monkeypatch.delenv("METOMAIL_GOOGLE_CLIENT_SECRET", raising=False)
    assert oauth.load_client(tmp_path) is None
    oauth.save_client(tmp_path, " cid-123456.apps.googleusercontent.com ", "GOCSPX-abc ")
    path = oauth.client_file(tmp_path)
    assert _mode(path) == 0o600 and _mode(path.parent) == 0o700
    client = oauth.load_client(tmp_path)
    assert client == oauth.Client("cid-123456.apps.googleusercontent.com", "GOCSPX-abc", "file")
    monkeypatch.setenv("METOMAIL_GOOGLE_CLIENT_ID", "env-client-id")
    monkeypatch.setenv("METOMAIL_GOOGLE_CLIENT_SECRET", "env-secret")
    assert oauth.load_client(tmp_path) == oauth.Client("env-client-id", "env-secret", "env")


@pytest.mark.parametrize(
    ("cid", "secret"),
    [
        ("", "s"),
        ("short", "s"),
        ("has space in it", "s"),
        ("cid-123456", ""),
        ("cid-123456", "two words"),
        ("cid-123456", "line\nbreak"),
    ],
)
def test_client_values_are_checked(tmp_path: Path, cid: str, secret: str) -> None:
    with pytest.raises(oauth.OAuthError):
        oauth.save_client(tmp_path, cid, secret)
    assert not oauth.client_file(tmp_path).exists()


# --- XOAUTH2 ----------------------------------------------------------------------------


def test_xoauth2_string_follows_googles_format() -> None:
    assert xoauth2("me@gmail.com", "ya29.x") == b"user=me@gmail.com\x01auth=Bearer ya29.x\x01\x01"
    with pytest.raises(ValueError):
        xoauth2("me@gmail.com\x01auth=Bearer other", "t")


# --- from the independent review (2026-12-07) ----------------------------------------


def test_removing_a_grant_waits_for_a_refresh_in_flight(tmp_path: Path, google: FakeGoogle) -> None:
    """Switching to a password and back while a refresh runs must not let the
    old grant's token overwrite the new one."""
    oauth.save_grant(tmp_path, _grant(google, "rt-old"))
    google.delay, google.access_token = 0.8, "from-old-grant"
    worker = threading.Thread(target=lambda: oauth.access_token(tmp_path))
    worker.start()
    time.sleep(0.3)
    oauth.delete_grant(tmp_path)
    oauth.save_grant(tmp_path, _grant(google, "rt-new"), oauth.Token("new", time.time() + 3600))
    worker.join()
    assert oauth.access_token(tmp_path) == "new"
    assert oauth.load_grant(tmp_path).refresh_token == "rt-new"


@pytest.mark.parametrize("rotate", [None, "rt-2"])
def test_a_refresh_does_not_bring_back_a_removed_account(
    tmp_path: Path, google: FakeGoogle, rotate: str | None
) -> None:
    account_dir = tmp_path / "accounts" / "me"
    oauth.save_grant(account_dir, _grant(google))
    google.delay, google.rotate_to = 0.8, rotate
    errors: list[Exception] = []

    def refresh() -> None:
        try:
            oauth.access_token(account_dir)
        except oauth.OAuthError as exc:
            errors.append(exc)

    worker = threading.Thread(target=refresh)
    worker.start()
    time.sleep(0.3)
    # Removed while Google answers. Accounts.delete waits for the lock; this
    # checks the refresh itself, for whoever does not (an orphaned PassCmd).
    account_dir.rename(tmp_path / "accounts" / ".deleting-me")
    worker.join()
    assert not account_dir.exists()
    assert len(errors) == 1 and errors[0].kind == "auth"
    # Nor does a later caller, e.g. an orphaned PassCmd.
    with pytest.raises(oauth.OAuthError):
        oauth.access_token(account_dir)
    assert not account_dir.exists()
