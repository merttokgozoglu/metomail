"""Shared setup for the end-to-end tests against a real IMAP server (Dovecot).

Needs notmuch, mbsync and a Dovecot reachable at METOMAIL_TEST_IMAP
(default ``dovecot:143``), which `docker compose -f docker-compose.dev.yml`
provides and CI runs as a service. Every test uses its own mailbox.
"""

from __future__ import annotations

import os
import uuid

import pytest
from fastapi.testclient import TestClient

from tests.conftest import have_mail_tools, sync
from tests.integration import seed

HOST, _, PORT = os.environ.get("METOMAIL_TEST_IMAP", "dovecot:143").partition(":")
PASSWORD = "devpassword"


def _reachable() -> bool:
    import socket

    try:
        socket.create_connection((HOST, int(PORT or 143)), timeout=2).close()
        return True
    except OSError:
        return False


AVAILABLE = have_mail_tools() and _reachable()


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if AVAILABLE:
        return
    skip = pytest.mark.skip(reason="needs notmuch, mbsync and a test IMAP server")
    for item in items:
        if "integration" in item.keywords:
            item.add_marker(skip)


@pytest.fixture
def user() -> str:
    return f"t{uuid.uuid4().hex[:10]}@metomail.test"


@pytest.fixture
def account(app_client: TestClient, user: str) -> dict:
    seed.seed(HOST, int(PORT or 143), user, PASSWORD)
    imap = {"host": HOST, "port": int(PORT or 143), "security": "none", "username": user}
    r = app_client.post(
        "/api/accounts/test", json={"email": user, "imap": imap, "password": PASSWORD}
    )
    assert r.status_code == 200, r.text
    r = app_client.post(
        "/api/accounts",
        json={"email": user, "imap": imap, "password": PASSWORD, "name": "Test User"},
    )
    assert r.status_code == 201, r.text
    acct = r.json()
    status = sync(app_client, acct["id"])
    assert status["state"] == "idle", status
    return acct


def imap(user: str):
    return seed.connect(HOST, int(PORT or 143), user, PASSWORD)


def threads(client: TestClient, account_id: str, q: str) -> dict:
    r = client.get(f"/api/accounts/{account_id}/threads", params={"q": q})
    assert r.status_code == 200, r.text
    return r.json()
