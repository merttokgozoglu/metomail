"""Changing an account's servers after it was added."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient

from metomail.accounts import Account, Server
from metomail.api import accounts as accounts_api
from metomail.credentials import Credential, Password

FOUND = {
    "provider": "generic",
    "topology": "folders",
    "separator": "/",
    "roles": {"inbox": "INBOX"},
    "gmail_labels": False,
    "folders": [],
    "unresolved": [],
}


@pytest.fixture
def checks(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Server, Credential]]:
    seen: list[tuple[str, Server, Credential]] = []

    def probe(server: Server, credential: Credential) -> dict[str, Any]:
        seen.append(("imap", server, credential))
        return dict(FOUND)

    def check(server: Server, credential: Credential) -> None:
        seen.append(("smtp", server, credential))
        if server.host == "smtp.refuses.test":
            from fastapi import HTTPException

            raise HTTPException(status_code=422, detail={"message": "rejected", "kind": "auth"})

    monkeypatch.setattr(accounts_api, "_probe", probe)
    monkeypatch.setattr(accounts_api, "_check_smtp", check)
    return seen


def _account(client: TestClient, smtp: bool = False) -> Account:
    ctx = client.app.state.ctx  # type: ignore[attr-defined]
    account = Account(
        id="me",
        email="me@example.test",
        imap=Server("imap.example.test", 993, "ssl", "me"),
        smtp=Server("smtp.example.test", 465, "ssl", "me") if smtp else None,
        roles={"inbox": "INBOX"},
    )
    ctx.accounts.save(account, imap_password="imap-pw")
    ctx.attach(account)
    return account


SMTP = {"host": "smtp.example.test", "port": 587, "security": "starttls", "username": "me"}


def test_sending_can_be_added_later_and_is_checked_first(
    app_client: TestClient, checks: list
) -> None:
    _account(app_client)
    r = app_client.patch("/api/accounts/me", json={"smtp": SMTP})
    assert r.status_code == 200, r.text
    assert r.json()["smtp"] == SMTP
    # Checked with the account's own password before it was saved.
    assert checks == [("smtp", Server(**SMTP), Password("imap-pw"))]


def test_a_refused_smtp_login_changes_nothing(app_client: TestClient, checks: list) -> None:
    _account(app_client)
    bad = {**SMTP, "host": "smtp.refuses.test"}
    r = app_client.patch("/api/accounts/me", json={"smtp": bad, "smtp_password": "other"})
    assert r.status_code == 422
    assert checks[-1][2] == Password("other")
    assert app_client.get("/api/accounts/me").json()["smtp"] is None
    ctx = app_client.app.state.ctx  # type: ignore[attr-defined]
    assert not ctx.accounts.password_file("me", "smtp").exists()


def test_sending_can_be_turned_off(app_client: TestClient, checks: list) -> None:
    _account(app_client, smtp=True)
    ctx = app_client.app.state.ctx  # type: ignore[attr-defined]
    ctx.accounts.save(ctx.accounts.require("me"), smtp_password="smtp-pw")
    r = app_client.patch("/api/accounts/me", json={"smtp_off": True})
    assert r.status_code == 200, r.text
    assert r.json()["smtp"] is None
    assert not ctx.accounts.password_file("me", "smtp").exists()
    assert checks == []
