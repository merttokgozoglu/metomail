from __future__ import annotations

import io
import os
import shutil
import time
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


# --- metomail import ----------------------------------------------------------


@pytest.fixture
def export(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("METOMAIL_DATA_DIR", str(tmp_path / "data"))
    root = tmp_path / "TutaExport-2026-12-21"
    for folder, name in (("Inbox", "a"), ("Inbox", "b"), ("Projects", "c")):
        path = root / folder / f"{name}.eml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"From: x@x.test\nSubject: {name}\nMessage-ID: <{name}@x>\n\n{name}\n")
        os.utime(path, (1_700_000_000, 1_700_000_000))
    return root


def test_import_dry_run_shows_the_folders_and_writes_nothing(
    export: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["import", str(export), "--dry-run"]) == 0
    (export / "link").symlink_to(export / "Inbox")
    capsys.readouterr()
    assert cli.main(["import", str(export), "--dry-run", "--new-local", "me@tuta.com"]) == 4
    out, err = capsys.readouterr()
    assert "Tuta export, 3 messages" in out and "-> inbox (2)" in out and "'Projects' (1)" in out
    assert "Not followed: 1 symbolic links" in err
    assert not (tmp_path / "data").exists()


def test_import_needs_one_account(export: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["import", str(export)]) == 2
    assert "--account ID or --new-local EMAIL" in capsys.readouterr().err
    assert cli.main(["import", str(export), "--account", "nobody"]) == 1
    assert "No account 'nobody' (accounts: none yet)" in capsys.readouterr().err
    assert cli.main(["import", str(export.parent / "nowhere"), "--dry-run"]) == 1


@pytest.mark.skipif(not shutil.which("notmuch"), reason="needs notmuch")
def test_import_into_a_new_archive_and_again(
    export: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["import", str(export), "--new-local", "me@tuta.com", "--name", "Me"]) == 0
    out = capsys.readouterr().out
    assert "3 imported, 0 already there, 0 skipped" in out
    aid = out.split("Created the local archive ")[1].split()[0]
    assert cli.main(["import", str(export), "--account", aid]) == 0
    assert "0 imported, 3 already there, 0 skipped" in capsys.readouterr().out
    assert cli.main(["import", str(export), "--account", "nobody"]) == 1
    assert f"(accounts: {aid})" in capsys.readouterr().err


@pytest.mark.skipif(not shutil.which("notmuch"), reason="needs notmuch")
def test_import_exits_0_only_when_all_of_it_is_in(
    export: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`metomail import x && rm -r x` must not delete what was not taken."""
    from metomail import importer

    monkeypatch.setattr(importer, "SETTLE_SECONDS", 0.2)
    late = export / "Inbox" / "late.eml"
    late.write_text("From: x@x.test\nSubject: late\n\nlate\n")
    os.utime(late, (time.time() + 0.3, time.time() + 0.3))  # still being written, for a while
    monkeypatch.setattr(importer.time, "time", lambda: late.stat().st_mtime)
    assert cli.main(["import", str(export), "--new-local", "me@tuta.com"]) == 4
    out, err = capsys.readouterr()
    assert "1 still being written" in out and "Keep it." in err
    monkeypatch.undo()
    monkeypatch.setenv("METOMAIL_DATA_DIR", str(export.parent / "data"))
    os.utime(late, (1_700_000_000, 1_700_000_000))
    aid = out.split("Created the local archive ")[1].split()[0]
    deep = export.joinpath(*"abcdefghijklmn")
    deep.mkdir(parents=True)
    assert cli.main(["import", str(export), "--account", aid]) == 4
    assert "nested more than" in capsys.readouterr().err
    shutil.rmtree(export / "a")
    assert cli.main(["import", str(export), "--account", aid]) == 0


def test_the_import_folder_can_be_elsewhere(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from metomail.settings import Settings

    monkeypatch.setenv("METOMAIL_DATA_DIR", str(tmp_path / "data"))
    assert Settings.from_env().imports == tmp_path / "data" / "import"
    monkeypatch.setenv("METOMAIL_IMPORT_DIR", " ~/exports ")
    monkeypatch.setenv("HOME", str(tmp_path))
    assert Settings.from_env().imports == tmp_path / "exports"
