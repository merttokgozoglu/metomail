from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from metomail.app import create_app
from metomail.auth import Auth, hash_password, verify_password
from metomail.settings import Settings
from metomail.store import Store
from tests.conftest import TEST_PASSWORD

ORIGIN = {"Origin": "http://localhost"}


def test_scrypt_round_trip() -> None:
    h = hash_password("hunter2hunter2")
    assert h.startswith("scrypt$")
    assert verify_password("hunter2hunter2", h)
    assert not verify_password("wrong", h)


def test_legacy_pbkdf2_hashes_still_verify() -> None:
    salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", b"old-password", salt, 200_000)
    legacy = f"{salt.hex()}:{digest.hex()}"
    assert verify_password("old-password", legacy)
    assert not verify_password("other", legacy)


@pytest.mark.parametrize("stored", ["", "garbage", "scrypt$1$2", "zz:zz"])
def test_malformed_hashes_never_verify(stored: str) -> None:
    assert not verify_password("anything", stored)


def test_password_change_ends_sessions(tmp_path: Path) -> None:
    auth = Auth(Store(tmp_path / "db.sqlite"))
    auth.set_password("first-password")
    token, _ = auth.create_session()
    assert auth.get_session(token) is not None
    auth.set_password("second-password")
    assert auth.get_session(token) is None


def test_short_passwords_are_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        Auth(Store(tmp_path / "db.sqlite")).set_password("short")


def test_setup_token_exists_only_before_a_password(tmp_path: Path) -> None:
    auth = Auth(Store(tmp_path / "db.sqlite"))
    token = auth.setup_token()
    assert token and auth.check_setup_token(token)
    assert not auth.check_setup_token("wrong")
    auth.set_password("a-good-password")
    assert auth.setup_token() is None
    assert not auth.check_setup_token(token)


def test_lockout_after_repeated_failures(tmp_path: Path) -> None:
    auth = Auth(Store(tmp_path / "db.sqlite"))
    for _ in range(auth.MAX_FAILURES):
        assert not auth.is_locked_out("1.2.3.4")
        auth.record_failure("1.2.3.4")
    assert auth.is_locked_out("1.2.3.4")
    assert not auth.is_locked_out("5.6.7.8")


def test_sessions_survive_a_restart(tmp_path: Path) -> None:
    db = tmp_path / "db.sqlite"
    auth = Auth(Store(db))
    auth.set_password("a-good-password")
    token, csrf = auth.create_session()
    again = Auth(Store(db))
    session = again.get_session(token)
    assert session is not None and session.csrf_token == csrf


# --- over HTTP -------------------------------------------------------------------


@pytest.fixture
def fresh(settings: Settings):
    app = create_app(settings, start_sync=False)
    with TestClient(app, base_url="http://localhost") as client:
        yield client


def test_first_run_requires_setup(fresh: TestClient) -> None:
    status = fresh.get("/api/auth/status").json()
    assert status == {
        "auth_required": True,
        "authenticated": False,
        "setup_required": True,
        "csrf_token": None,
    }
    assert fresh.get("/api/accounts").status_code == 401


def test_setup_needs_the_code_from_the_log(fresh: TestClient) -> None:
    r = fresh.post(
        "/api/auth/setup", json={"token": "guess", "password": TEST_PASSWORD}, headers=ORIGIN
    )
    assert r.status_code == 403
    token = fresh.app.state.ctx.auth.setup_token()  # type: ignore[attr-defined]
    r = fresh.post(
        "/api/auth/setup", json={"token": token, "password": TEST_PASSWORD}, headers=ORIGIN
    )
    assert r.status_code == 200
    assert "metomail_session" in r.cookies
    # Only once.
    r = fresh.post(
        "/api/auth/setup", json={"token": token, "password": "another-one"}, headers=ORIGIN
    )
    assert r.status_code == 409


def test_login_logout_cycle(app_client: TestClient) -> None:
    app_client.post("/api/auth/logout")
    assert app_client.get("/api/accounts").status_code == 401
    assert (
        app_client.post("/api/auth/login", json={"password": "nope"}, headers=ORIGIN).status_code
        == 401
    )
    r = app_client.post("/api/auth/login", json={"password": TEST_PASSWORD}, headers=ORIGIN)
    assert r.status_code == 200
    app_client.headers["X-CSRF-Token"] = r.json()["csrf_token"]
    assert app_client.get("/api/accounts").status_code == 200


def test_writes_need_the_csrf_token(app_client: TestClient) -> None:
    good = app_client.headers.pop("X-CSRF-Token")
    r = app_client.post("/api/preferences", json={"conversation_view": False})
    assert r.status_code == 403
    app_client.headers["X-CSRF-Token"] = "forged"
    assert app_client.post("/api/preferences", json={}).status_code == 403
    app_client.headers["X-CSRF-Token"] = good
    assert app_client.post("/api/preferences", json={"conversation_view": False}).status_code == 200


def test_cross_origin_writes_are_refused(app_client: TestClient) -> None:
    r = app_client.post("/api/preferences", json={}, headers={"Origin": "https://evil.example"})
    assert r.status_code == 403


def test_change_password_requires_the_current_one(app_client: TestClient) -> None:
    r = app_client.post("/api/auth/password", json={"current": "wrong", "new": "new-password-1"})
    assert r.status_code == 403
    r = app_client.post(
        "/api/auth/password", json={"current": TEST_PASSWORD, "new": "new-password-1"}
    )
    assert r.status_code == 200
    app_client.headers["X-CSRF-Token"] = r.json()["csrf_token"]
    assert app_client.get("/api/accounts").status_code == 200


def test_security_headers(app_client: TestClient) -> None:
    r = app_client.get("/api/health")
    assert r.headers["x-content-type-options"] == "nosniff"
    assert "frame-ancestors 'self'" in r.headers["content-security-policy"]
    assert r.headers["cache-control"] == "no-store"


def test_auth_disabled_only_answers_loopback_names(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path / "d", auth_enabled=False, sync_interval=0)
    app = create_app(settings, start_sync=False)
    with TestClient(app, base_url="http://localhost") as client:
        assert client.get("/api/accounts").status_code == 200
        rebound = client.get("/api/accounts", headers={"Host": "attacker.example"})
        assert rebound.status_code == 421
        # Without auth there is no CSRF token, so an Origin is required instead.
        assert client.post("/api/preferences", json={}).status_code == 403
        assert client.post("/api/preferences", json={}, headers=ORIGIN).status_code == 200


def test_auth_disabled_rejects_other_localhost_ports(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path / "d", auth_enabled=False, sync_interval=0)
    app = create_app(settings, start_sync=False)
    with TestClient(app, base_url="http://localhost:9700") as client:
        evil = client.post("/api/preferences", json={}, headers={"Origin": "http://localhost:8080"})
        assert evil.status_code == 403
        ok = client.post("/api/preferences", json={}, headers={"Origin": "http://localhost:9700"})
        assert ok.status_code == 200


def test_the_setup_code_survives_a_restart_and_goes_with_the_password(tmp_path: Path) -> None:
    store = Store(tmp_path / "db.sqlite")
    first = Auth(store).setup_token()
    # A new process (a restart, or `metomail setup-code`) sees the same code.
    assert Auth(Store(tmp_path / "db.sqlite")).setup_token() == first
    Auth(store).set_password("long enough password")
    assert store.get_meta("setup_token") is None
    assert Auth(store).setup_token() is None


def test_setup_code_command(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from metomail.cli import main

    data = tmp_path / "data"
    monkeypatch.setenv("METOMAIL_DATA_DIR", str(data))
    assert main(["setup-code"]) == 0
    code = capsys.readouterr().out.strip()
    assert code and Auth(Store(data / "metomail.db")).check_setup_token(code)
    Auth(Store(data / "metomail.db")).set_password("long enough password")
    assert main(["setup-code"]) == 3
    assert capsys.readouterr().out == ""


def test_new_addresses_do_not_buy_new_guesses(tmp_path: Path) -> None:
    auth = Auth(Store(tmp_path / "db.sqlite"))
    allowed = sum(auth.begin_attempt(f"10.0.{i // 250}.{i % 250}") for i in range(200))
    assert allowed == auth.MAX_FAILURES_ALL
    assert not auth.begin_attempt("192.0.2.1")
    assert auth.retry_after("192.0.2.1") > 0
    # Refused guesses leave nothing behind per invented address.
    assert len(auth._attempts) == auth.MAX_FAILURES_ALL


def test_forwarded_addresses_cannot_bypass_the_lockout(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In the container every direct client arrives from the Docker gateway,
    which is a trusted proxy, so X-Forwarded-For named the client: a new
    address per guess was never locked out (measured on a container: locked
    out after 10 guesses, then 5 of 5 checked again with new addresses)."""
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    monkeypatch.setattr(Auth, "check_password", lambda self, password: False)
    app = create_app(settings, start_sync=False)
    with TestClient(
        ProxyHeadersMiddleware(app, trusted_hosts="*"), base_url="http://localhost"
    ) as c:
        app.state.ctx.auth.set_password(TEST_PASSWORD)
        codes = [
            c.post(
                "/api/auth/login",
                json={"password": f"guess {i}"},
                headers={**ORIGIN, "X-Forwarded-For": f"10.9.{i // 250}.{i % 250}"},
            ).status_code
            for i in range(60)
        ]
    assert codes.count(401) == Auth.MAX_FAILURES_ALL
    assert set(codes[Auth.MAX_FAILURES_ALL :]) == {429}


def test_a_lockout_says_how_long_it_lasts(app_client: TestClient) -> None:
    for _ in range(Auth.MAX_FAILURES):
        app_client.post("/api/auth/login", json={"password": "wrong"})
    r = app_client.post("/api/auth/login", json={"password": TEST_PASSWORD})
    assert r.status_code == 429
    assert r.json()["detail"] == "Too many attempts. Try again in 5 minutes."
    assert 1 <= int(r.headers["retry-after"]) <= Auth.WINDOW
