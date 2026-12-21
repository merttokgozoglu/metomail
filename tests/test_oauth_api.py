"""The Google sign-in API: client setup, consent, new and switched accounts.

IMAP and SMTP are stubbed here (tests/integration/test_oauth.py runs the real
thing against Dovecot); what matters is what gets stored, what is refused, and
that no secret reaches a response or the database.
"""

from __future__ import annotations

import stat
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from metomail import oauth
from metomail.accounts import Account, Server
from metomail.api import accounts as accounts_api
from metomail.api import oauth as oauth_api
from metomail.credentials import Bearer, Credential, Password
from tests.fake_google import FakeGoogle

SECRET = "GOCSPX-test-secret"
CLIENT_ID = "1234-test.apps.googleusercontent.com"
FOUND = {
    "provider": "gmail",
    "topology": "allmail",
    "separator": "/",
    "prefix": "",
    "roles": {"inbox": "INBOX", "all": "[Gmail]/All Mail", "sent": "[Gmail]/Sent Mail"},
    "gmail_labels": True,
    "folders": [],
    "unresolved": [],
}


@pytest.fixture
def logins(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, Credential]]:
    """Stubbed IMAP probe and SMTP check, recording what they were given."""
    seen: list[tuple[str, str, Credential]] = []

    def probe(server: Server, credential: Credential) -> dict[str, Any]:
        seen.append(("imap", server.username, credential))
        return dict(FOUND)

    def check(server: Server, credential: Credential) -> None:
        seen.append(("smtp", server.username, credential))

    for module in (oauth_api, accounts_api):
        monkeypatch.setattr(module, "_probe", probe)
        monkeypatch.setattr(module, "_check_smtp", check)
    return seen


def _state(url: str) -> str:
    return parse_qs(urlsplit(url).query)["state"][0]


def _client(app_client: TestClient) -> None:
    r = app_client.put(
        "/api/oauth/google/client", json={"client_id": CLIENT_ID, "client_secret": SECRET}
    )
    assert r.status_code == 200, r.text


def _sign_in(
    app_client: TestClient,
    google: FakeGoogle,
    email: str = "me@gmail.com",
    as_: str | None = None,
    account_id: str | None = None,
    pasted: bool = False,
    **headers: str,
) -> Any:
    body = {"account_id": account_id} if account_id else {"email": email, "name": "Me"}
    r = app_client.post("/api/oauth/google/start", json=body, headers=headers)
    assert r.status_code == 200, r.text
    started = r.json()
    code = google.approve(started["url"], as_ or email)
    state = _state(started["url"])
    if pasted:
        body = {"url": f"{started['redirect_uri']}?state={state}&code={code}&scope=x"}
    else:
        body = {"state": state, "code": code}
    return app_client.post("/api/oauth/google/complete", json=body)


def test_client_setup_never_shows_the_secret(app_client: TestClient, settings: Any) -> None:
    r = app_client.get("/api/oauth")
    assert r.json()["google"]["configured"] is False
    _client(app_client)
    r = app_client.get("/api/oauth")
    assert r.json()["google"] == {
        "configured": True,
        "client_id": CLIENT_ID,
        "source": "file",
        "docs": oauth_api.DOCS,
    }
    assert SECRET not in r.text
    path = oauth.client_file(settings.data_dir)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    r = app_client.delete("/api/oauth/google/client")
    assert r.json()["configured"] is False and not path.exists()


def test_a_client_from_the_environment_is_read_only(
    app_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("METOMAIL_GOOGLE_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("METOMAIL_GOOGLE_CLIENT_SECRET", SECRET)
    assert app_client.get("/api/oauth").json()["google"]["source"] == "env"
    r = app_client.put(
        "/api/oauth/google/client", json={"client_id": "other-client-id", "client_secret": "x"}
    )
    assert r.status_code == 409
    assert app_client.delete("/api/oauth/google/client").status_code == 409


def test_sign_in_needs_a_client(app_client: TestClient) -> None:
    r = app_client.post("/api/oauth/google/start", json={"email": "me@gmail.com"})
    assert r.status_code == 409
    assert r.json()["detail"]["kind"] == "config"


def test_start_redirects_back_to_a_loopback_ui_and_asks_to_paste_otherwise(
    app_client: TestClient,
) -> None:
    _client(app_client)
    r = app_client.post("/api/oauth/google/start", json={"email": "me@gmail.com"})
    assert (r.json()["mode"], r.json()["redirect_uri"]) == ("redirect", "http://localhost/")
    assert SECRET not in r.text
    # Behind a reverse proxy (auth on: proxies drop ports, the Origin check
    # compares host names, so use the same host with https).
    r = app_client.post(
        "/api/oauth/google/start",
        json={"email": "me@gmail.com"},
        headers={"Origin": "https://localhost"},
    )
    assert (r.json()["mode"], r.json()["redirect_uri"]) == ("paste", oauth.PASTE_REDIRECT)


def test_sign_in_adds_an_account_that_keeps_its_secrets_on_disk(
    app_client: TestClient, google: FakeGoogle, logins: list, settings: Any
) -> None:
    _client(app_client)
    r = _sign_in(app_client, google)
    assert r.status_code == 200, r.text
    assert r.json()["created"] is True
    account = r.json()["account"]
    assert account["auth"] == "oauth"
    assert account["imap"] == {
        "host": "imap.gmail.com",
        "port": 993,
        "security": "ssl",
        "username": "me@gmail.com",
    }
    assert account["smtp"]["host"] == "smtp.gmail.com"
    assert account["topology"] == "allmail" and account["save_sent"] is False
    # IMAP and SMTP were checked with the new access token.
    assert [(k, u) for k, u, _ in logins] == [("imap", "me@gmail.com"), ("smtp", "me@gmail.com")]
    assert all(c == Bearer("at-1") for _, _, c in logins)

    ctx = app_client.app.state.ctx  # type: ignore[attr-defined]
    directory = ctx.accounts.dir(account["id"])
    assert stat.S_IMODE((directory / oauth.GRANT_FILE).stat().st_mode) == 0o600
    assert stat.S_IMODE((directory / oauth.TOKEN_FILE).stat().st_mode) == 0o600
    assert not ctx.accounts.password_file(account["id"]).exists()
    grant = oauth.load_grant(directory)
    assert (grant.refresh_token, grant.client_secret) == ("rt-1", SECRET)
    assert ctx.accounts.credential(ctx.accounts.require(account["id"])) == Bearer("at-1")

    # No secret anywhere the API or the database shows.
    listing = app_client.get("/api/accounts").text
    rows = ctx.store.query("SELECT data FROM accounts")
    for text in (r.text, listing, *(row["data"] for row in rows)):
        for secret in ("rt-1", "at-1", SECRET):
            assert secret not in text
    rc = ctx.accounts.mbsyncrc(account["id"])
    assert "AuthMechs XOAUTH2" in rc.read_text() and "at-1" not in rc.read_text()


def test_a_pasted_address_completes_the_sign_in(
    app_client: TestClient, google: FakeGoogle, logins: list
) -> None:
    _client(app_client)
    r = _sign_in(app_client, google, pasted=True, Origin="https://localhost")
    assert r.status_code == 200, r.text
    assert google.requests[0]["redirect_uri"] == oauth.PASTE_REDIRECT


def test_a_sign_in_cannot_be_completed_twice(
    app_client: TestClient, google: FakeGoogle, logins: list
) -> None:
    _client(app_client)
    r = app_client.post("/api/oauth/google/start", json={"email": "me@gmail.com"})
    url = r.json()["url"]
    state = _state(url)
    code = google.approve(url, "me@gmail.com")
    first = app_client.post("/api/oauth/google/complete", json={"state": state, "code": code})
    assert first.status_code == 200
    again = app_client.post("/api/oauth/google/complete", json={"state": state, "code": code})
    assert again.status_code == 422
    assert len(app_client.get("/api/accounts").json()["accounts"]) == 1


def test_signing_in_as_another_google_account_is_refused(
    app_client: TestClient, google: FakeGoogle, logins: list
) -> None:
    _client(app_client)
    r = _sign_in(app_client, google, email="me@gmail.com", as_="someone.else@gmail.com")
    assert r.status_code == 422
    assert "someone.else@gmail.com" in r.json()["detail"]["message"]
    assert logins == []
    assert app_client.get("/api/accounts").json()["accounts"] == []


def test_a_cancelled_consent_says_so(app_client: TestClient, google: FakeGoogle) -> None:
    _client(app_client)
    r = app_client.post("/api/oauth/google/start", json={"email": "me@gmail.com"})
    state = _state(r.json()["url"])
    r = app_client.post(
        "/api/oauth/google/complete",
        json={"url": f"http://localhost/?error=access_denied&state={state}"},
    )
    assert r.status_code == 422
    assert r.json()["detail"]["message"] == "Google sign-in was cancelled"


def test_an_address_without_state_is_explained(app_client: TestClient) -> None:
    r = app_client.post("/api/oauth/google/complete", json={"url": "http://127.0.0.1:41771/"})
    assert r.status_code == 422
    assert "address bar" in r.json()["detail"]["message"]


def _password_account(app_client: TestClient, provider: str = "gmail") -> Account:
    ctx = app_client.app.state.ctx  # type: ignore[attr-defined]
    account = Account(
        id="me-gmail",
        email="me@gmail.com",
        imap=Server("imap.gmail.com", 993, "ssl", "me@gmail.com"),
        smtp=Server("smtp.gmail.com", 465, "ssl", "me@gmail.com"),
        provider=provider,
        topology="allmail",
        roles=dict(FOUND["roles"]),  # type: ignore[arg-type]
    )
    ctx.accounts.save(account, imap_password="app-password", smtp_password="smtp-app-password")
    ctx.attach(account)
    return account


def test_an_app_password_account_switches_to_google_and_back(
    app_client: TestClient, google: FakeGoogle, logins: list
) -> None:
    ctx = app_client.app.state.ctx  # type: ignore[attr-defined]
    account = _password_account(app_client)
    _client(app_client)
    r = _sign_in(app_client, google, account_id=account.id)
    assert r.status_code == 200, r.text
    assert r.json()["created"] is False and r.json()["account"]["auth"] == "oauth"
    assert not ctx.accounts.password_file(account.id, "imap").exists()
    assert not ctx.accounts.password_file(account.id, "smtp").exists()
    assert oauth.has_grant(ctx.accounts.dir(account.id))
    assert ctx.service(account.id).account.auth == "oauth"

    # An SMTP password makes no sense for a Google sign-in.
    r = app_client.patch(f"/api/accounts/{account.id}", json={"smtp_password": "x"})
    assert r.status_code == 400

    # Back to an app password: the grant goes.
    r = app_client.patch(f"/api/accounts/{account.id}", json={"password": "new-app-password"})
    assert r.status_code == 200, r.text
    assert r.json()["auth"] == "password"
    assert logins[-1] == ("imap", "me@gmail.com", Password("new-app-password"))
    assert not oauth.has_grant(ctx.accounts.dir(account.id))
    assert ctx.accounts.password(account.id) == "new-app-password"


def test_switching_needs_the_same_google_account(
    app_client: TestClient, google: FakeGoogle, logins: list
) -> None:
    ctx = app_client.app.state.ctx  # type: ignore[attr-defined]
    account = _password_account(app_client)
    _client(app_client)
    r = _sign_in(app_client, google, account_id=account.id, as_="other@gmail.com")
    assert r.status_code == 422
    assert ctx.accounts.password(account.id) == "app-password"
    assert ctx.accounts.require(account.id).auth == "password"


def test_only_google_accounts_sign_in_with_google(app_client: TestClient) -> None:
    account = _password_account(app_client, provider="generic")
    _client(app_client)
    r = app_client.post("/api/oauth/google/start", json={"account_id": account.id})
    assert r.status_code == 400


def test_a_revoked_grant_shows_as_an_auth_error_when_editing(
    app_client: TestClient, google: FakeGoogle, logins: list
) -> None:
    _client(app_client)
    account = _sign_in(app_client, google).json()["account"]
    ctx = app_client.app.state.ctx  # type: ignore[attr-defined]
    (ctx.accounts.dir(account["id"]) / oauth.TOKEN_FILE).unlink()
    google.refresh_tokens.clear()
    imap = dict(account["imap"])
    r = app_client.patch(f"/api/accounts/{account['id']}", json={"imap": imap})
    assert r.status_code == 422
    assert r.json()["detail"]["kind"] == "auth"


# --- from the independent review (2026-12-07) ----------------------------------------


def test_switching_an_account_that_sends_through_a_relay_is_refused_before_any_login(
    app_client: TestClient, google: FakeGoogle, logins: list
) -> None:
    """A Google token must never reach a non-Google server: here the account's
    own SMTP relay, which got ``AUTH XOAUTH2 <token>`` in plaintext before."""
    ctx = app_client.app.state.ctx  # type: ignore[attr-defined]
    account = Account(
        id="me-gmail",
        email="me@gmail.com",
        imap=Server("imap.gmail.com", 993, "ssl", "me@gmail.com"),
        smtp=Server("relay.example.net", 587, "starttls", "relay-user"),
        provider="gmail",
        topology="allmail",
        roles=dict(FOUND["roles"]),  # type: ignore[arg-type]
    )
    ctx.accounts.save(account, imap_password="app-password", smtp_password="relay-secret")
    ctx.attach(account)
    _client(app_client)
    r = _sign_in(app_client, google, account_id=account.id)
    assert r.status_code == 422, r.text
    assert "relay.example.net" in r.json()["detail"]["message"]
    assert logins == []
    assert ctx.accounts.require(account.id).auth == "password"
    assert ctx.accounts.password(account.id, "smtp") == "relay-secret"


@pytest.mark.parametrize(
    "patch",
    [
        {
            "imap": {
                "host": "imap.example.net",
                "port": 993,
                "security": "ssl",
                "username": "me@gmail.com",
            }
        },
        {
            "imap": {
                "host": "imap.gmail.com",
                "port": 143,
                "security": "none",
                "username": "me@gmail.com",
            }
        },
        {
            "smtp": {
                "host": "smtp.example.net",
                "port": 465,
                "security": "ssl",
                "username": "me@gmail.com",
            }
        },
    ],
)
def test_an_oauth_account_keeps_googles_servers(
    app_client: TestClient, google: FakeGoogle, logins: list, patch: dict
) -> None:
    _client(app_client)
    account = _sign_in(app_client, google).json()["account"]
    logins.clear()
    r = app_client.patch(f"/api/accounts/{account['id']}", json=patch)
    assert r.status_code == 400, r.text
    assert logins == []
    after = app_client.get(f"/api/accounts/{account['id']}").json()
    assert (after["imap"], after["smtp"]) == (account["imap"], account["smtp"])


def test_too_many_fields_in_a_pasted_address_is_explained(app_client: TestClient) -> None:
    url = "http://127.0.0.1:41771/?" + "&".join(f"k{i}=v" for i in range(60)) + "&state=x&code=y"
    r = app_client.post("/api/oauth/google/complete", json={"url": url})
    assert r.status_code == 422


def test_a_token_refresh_during_deletion_does_not_bring_the_account_back(
    app_client: TestClient, google: FakeGoogle, logins: list
) -> None:
    import threading
    import time

    _client(app_client)
    account = _sign_in(app_client, google).json()["account"]
    ctx = app_client.app.state.ctx  # type: ignore[attr-defined]
    directory = ctx.accounts.dir(account["id"])
    (directory / oauth.TOKEN_FILE).unlink()
    google.delay, google.rotate_to = 0.8, "rt-2"
    errors: list[oauth.OAuthError] = []

    def refresh() -> None:
        try:
            oauth.access_token(directory)
        except oauth.OAuthError as exc:
            errors.append(exc)

    worker = threading.Thread(target=refresh)
    worker.start()
    time.sleep(0.3)
    assert app_client.delete(f"/api/accounts/{account['id']}").status_code == 200
    worker.join()
    assert [e.kind for e in errors] == ["auth"]
    assert not directory.exists()
    assert not list(directory.parent.glob(".deleting-*"))
