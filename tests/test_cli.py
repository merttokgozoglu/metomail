from __future__ import annotations

import io
from pathlib import Path

import pytest

from metomail import cli
from metomail.auth import Auth
from metomail.store import Store


def test_set_password_from_stdin(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("METOMAIL_DATA_DIR", str(tmp_path))
    monkeypatch.setattr("sys.stdin", io.StringIO("a-long-new-password\n"))
    assert cli.main(["set-password"]) == 0
    assert "Password changed" in capsys.readouterr().out
    assert Auth(Store(tmp_path / "metomail.db")).check_password("a-long-new-password")


def test_set_password_refuses_short_ones(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("METOMAIL_DATA_DIR", str(tmp_path))
    monkeypatch.setattr("sys.stdin", io.StringIO("short\n"))
    assert cli.main(["set-password"]) == 1


def test_settings_from_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from metomail.settings import Settings

    monkeypatch.setenv("METOMAIL_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("METOMAIL_TRUSTED_PROXIES", "10.0.0.0/8, 172.16.0.0/12")
    monkeypatch.setenv("METOMAIL_AUTH", "false")
    monkeypatch.setenv("METOMAIL_SYNC_INTERVAL", "-5")
    s = Settings.from_env()
    assert s.trusted_proxies == ("10.0.0.0/8", "172.16.0.0/12")
    assert s.auth_enabled is False
    assert s.sync_interval == 0
    monkeypatch.setenv("METOMAIL_PORT", "nope")
    with pytest.raises(ValueError):
        Settings.from_env()


def test_gateway_keyword_resolves_from_the_route_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from metomail import settings as settings_mod

    route = tmp_path / "route"
    route.write_text(
        "Iface\tDestination\tGateway\tFlags\n"
        "eth0\t00000000\t010011AC\t0003\n"  # 172.17.0.1
        "eth0\t000011AC\t00000000\t0001\n"
    )
    assert settings_mod.default_gateway(str(route)) == "172.17.0.1"
    monkeypatch.setattr(settings_mod, "default_gateway", lambda: "172.17.0.1")
    assert settings_mod.resolve_proxies(("127.0.0.1", "gateway")) == ["127.0.0.1", "172.17.0.1"]
    monkeypatch.setattr(settings_mod, "default_gateway", lambda: None)
    assert settings_mod.resolve_proxies(("gateway",)) == []


def test_a_missing_web_ui_is_logged(tmp_path, caplog) -> None:  # type: ignore[no-untyped-def]
    import logging

    from metomail.app import create_app
    from metomail.settings import Settings

    with caplog.at_level(logging.WARNING, logger="metomail"):
        create_app(
            Settings(data_dir=tmp_path / "d", frontend_dir=tmp_path / "nowhere"), start_sync=False
        )
    assert "No web UI found" in caplog.text
