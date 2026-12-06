from __future__ import annotations

import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from metomail.app import create_app
from metomail.settings import Settings

TEST_PASSWORD = "correct horse battery"


def have_mail_tools() -> bool:
    return bool(shutil.which("notmuch") and shutil.which("mbsync"))


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(data_dir=tmp_path / "data", sync_interval=0)


@pytest.fixture
def app_client(settings: Settings) -> Iterator[TestClient]:
    """A logged-in client for a fresh server. Sync workers do not run on their
    own; tests drive them with ``sync(client, account_id)``."""
    app = create_app(settings, start_sync=False)
    with TestClient(app, base_url="http://localhost") as client:
        ctx = app.state.ctx
        token = ctx.auth.setup_token()
        r = client.post(
            "/api/auth/setup",
            json={"token": token, "password": TEST_PASSWORD},
            headers={"Origin": "http://localhost"},
        )
        assert r.status_code == 200, r.text
        client.headers.update(
            {"X-CSRF-Token": r.json()["csrf_token"], "Origin": "http://localhost"}
        )
        yield client


def sync(client: TestClient, account_id: str) -> dict:
    ctx = client.app.state.ctx  # type: ignore[attr-defined]
    worker = ctx.engine.get(account_id)
    worker.sync()
    return worker.status.to_dict()
