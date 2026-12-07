"""Google sign-in end to end, against Dovecot speaking XOAUTH2.

Dovecot 2.3 checks an XOAUTH2 bearer token against its passdb like a
password, so the fake Google token endpoint hands out "devpassword" as the
access token. Everything else is real: imaplib's AUTHENTICATE XOAUTH2 when
the account is added and for server-side moves, and mbsync with the Cyrus
SASL XOAUTH2 plugin, getting its token from ``metomail oauth-token``.

There is no SMTP server in the development stack: the SMTP check at sign-in
is stubbed here and covered by tests/test_xoauth2.py instead.
"""

from __future__ import annotations

import json
import time
from dataclasses import replace
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from metomail import oauth
from metomail.api import oauth as oauth_api
from metomail.credentials import Bearer
from tests.conftest import sync
from tests.fake_google import FakeGoogle
from tests.integration import seed
from tests.integration.conftest import HOST, PASSWORD, PORT, imap, threads

pytestmark = pytest.mark.integration


@pytest.fixture
def dovecot_google(
    google: FakeGoogle, monkeypatch: pytest.MonkeyPatch
) -> tuple[FakeGoogle, list[Any]]:
    google.access_token = PASSWORD
    prov = replace(
        oauth.PROVIDERS["google"],
        imap=(HOST, int(PORT or 143), "none"),
        smtp=(HOST, 25, "none"),
    )
    monkeypatch.setitem(oauth.PROVIDERS, "google", prov)
    smtp_checks: list[Any] = []
    monkeypatch.setattr(oauth_api, "_check_smtp", lambda s, c: smtp_checks.append((s, c)))
    return google, smtp_checks


def _sign_in(client: TestClient, google: FakeGoogle, user: str, **body: str) -> Any:
    r = client.post("/api/oauth/google/start", json=body or {"email": user, "name": "Test"})
    assert r.status_code == 200, r.text
    url = r.json()["url"]
    code = google.approve(url, user)
    state = parse_qs(urlsplit(url).query)["state"][0]
    return client.post("/api/oauth/google/complete", json={"state": state, "code": code})


def _expire_token(client: TestClient, account_id: str) -> None:
    ctx = client.app.state.ctx  # type: ignore[attr-defined]
    path = ctx.accounts.dir(account_id) / oauth.TOKEN_FILE
    data = json.loads(path.read_text())
    data["expires_at"] = time.time() - 1
    path.write_text(json.dumps(data))


def test_google_sign_in_syncs_moves_and_reports_a_revoked_grant(
    app_client: TestClient, user: str, dovecot_google: tuple[FakeGoogle, list[Any]]
) -> None:
    google, smtp_checks = dovecot_google
    seed.seed(HOST, int(PORT or 143), user, PASSWORD)
    r = app_client.put(
        "/api/oauth/google/client",
        json={"client_id": "1234-test.apps.googleusercontent.com", "client_secret": "GOCSPX-x"},
    )
    assert r.status_code == 200

    # Adding the account probes the server with AUTHENTICATE XOAUTH2.
    r = _sign_in(app_client, google, user)
    assert r.status_code == 200, r.text
    account = r.json()["account"]
    aid = account["id"]
    assert account["auth"] == "oauth" and account["topology"] == "folders"
    assert smtp_checks and smtp_checks[0][1] == Bearer(PASSWORD)
    ctx = app_client.app.state.ctx  # type: ignore[attr-defined]
    assert not ctx.accounts.password_file(aid).exists()
    assert "AuthMechs XOAUTH2" in ctx.accounts.mbsyncrc(aid).read_text()

    # mbsync can only sign in through XOAUTH2 and the PassCmd here; refresh first.
    _expire_token(app_client, aid)
    status = sync(app_client, aid)
    assert status["state"] == "idle", status
    assert [q["grant_type"] for q in google.requests] == ["authorization_code", "refresh_token"]
    inbox = threads(app_client, aid, "in:inbox")
    assert inbox["total"] == seed.FOLDERS["INBOX"]

    # A server-side move signs in with the token as well.
    tid = inbox["threads"][0]["thread_id"]
    r = app_client.post(
        f"/api/accounts/{aid}/actions",
        json={"action": "archive", "thread_ids": [tid], "source": "inbox"},
    )
    assert r.status_code == 200, r.text
    assert sync(app_client, aid)["state"] == "idle"
    conn = imap(user)
    assert seed.folder_count(conn, "INBOX") == seed.FOLDERS["INBOX"] - 1
    assert seed.folder_count(conn, "Archive") == seed.FOLDERS["Archive"] + 1
    conn.logout()

    # The token is valid for Google but refused by the mail server: mbsync's
    # report of it is an auth error, not a crash.
    google.access_token = "not-the-password"
    _expire_token(app_client, aid)
    status = sync(app_client, aid)
    assert (status["state"], status["error_kind"]) == ("error", "auth"), status
    assert "Sign in with Google again" in status["error"]

    # Access revoked in the Google Account.
    google.refresh_tokens.clear()
    google.access_token = PASSWORD
    _expire_token(app_client, aid)
    status = sync(app_client, aid)
    assert (status["state"], status["error_kind"]) == ("error", "auth"), status
    assert "revoked" in status["error"]
    conn = imap(user)
    assert seed.folder_count(conn, "INBOX") == seed.FOLDERS["INBOX"] - 1, "mail touched"
    conn.logout()

    # Signing in again repairs it; mail and sync state stay.
    r = _sign_in(app_client, google, user, account_id=aid)
    assert r.status_code == 200, r.text
    assert r.json()["created"] is False
    status = sync(app_client, aid)
    assert status["state"] == "idle", status
    assert threads(app_client, aid, "in:inbox")["total"] == seed.FOLDERS["INBOX"] - 1

    # No token or secret in the database.
    for row in ctx.store.query("SELECT data FROM accounts"):
        for secret in (PASSWORD, "rt-1", "GOCSPX-x"):
            assert secret not in row["data"]
