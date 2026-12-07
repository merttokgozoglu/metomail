"""Names mbsync prints are not errors; errors it prints are not ignored.

From the robustness audit (2026-12-07): a folder called "Budget exceeded" kept
an account rate-limited for six hours, one called "Login failed" reported a
wrong password and froze the inbox, and an unreachable server synced
"successfully" (exit 1 was read as a partial sync).
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from metomail import sync as sync_mod
from tests.conftest import sync
from tests.integration import seed
from tests.integration.conftest import HOST, PASSWORD, PORT, imap

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    # Were a name still read as a rate limit, fail fast instead of backing off.
    monkeypatch.setattr(sync_mod.AdaptiveRate, "INITIAL_BACKOFF", 0)
    monkeypatch.setattr(sync_mod.AccountWorker, "MAX_RUN_SECONDS", 20)


def test_folders_named_like_errors_sync_normally(
    app_client: TestClient, account: dict, user: str
) -> None:
    conn = imap(user)
    for name in ("Budget exceeded", "Alerts/Login failed", "Too many cooks"):
        assert conn.create(f'"{name}"')[0] == "OK"
    conn.logout()
    worker = app_client.app.state.ctx.engine.get(account["id"])  # type: ignore[attr-defined]
    status = sync(app_client, account["id"])
    assert (status["state"], status["error_kind"], status["rate_limited"]) == ("idle", "", False)
    assert worker.rate.rate_limits == 0


def test_an_account_named_like_an_error_syncs_normally(app_client: TestClient, user: str) -> None:
    user = "throttle-exceeded-" + user
    seed.seed(HOST, int(PORT or 143), user, PASSWORD)
    imap_ = {"host": HOST, "port": int(PORT or 143), "security": "none", "username": user}
    r = app_client.post("/api/accounts", json={"email": user, "imap": imap_, "password": PASSWORD})
    assert r.status_code == 201, r.text
    status = sync(app_client, r.json()["id"])
    assert (status["state"], status["rate_limited"]) == ("idle", False), status


def test_an_unreachable_server_is_an_error_not_a_partial_sync(
    app_client: TestClient, account: dict
) -> None:
    ctx = app_client.app.state.ctx  # type: ignore[attr-defined]
    svc = ctx.service(account["id"])
    svc.account.imap.host = "no-such-host.invalid"
    status = sync(app_client, account["id"])
    assert (status["state"], status["error_kind"]) == ("error", "server"), status
    assert "Cannot resolve server" in status["error"]
