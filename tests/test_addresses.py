"""Recipient suggestions (product audit: the To field had no autocomplete)."""

from __future__ import annotations

import shutil
import time
import uuid
from pathlib import Path

import pytest

from metomail.accounts import Account, Accounts, Server
from metomail.maildir import reconcile, write_notmuch_config
from metomail.service import AccountService
from metomail.settings import Settings
from metomail.store import Store

pytestmark = pytest.mark.skipif(not shutil.which("notmuch"), reason="needs notmuch")


@pytest.fixture
def svc(tmp_path: Path) -> AccountService:
    settings = Settings(data_dir=tmp_path / "data")
    settings.ensure_dirs()
    store = Store(settings.db_path)
    accounts = Accounts(store, settings)
    acct = accounts.save(
        Account(
            id="a",
            email="Me@Example.test",
            imap=Server("imap.example.test", 993, "ssl", "me"),
            roles={"inbox": "INBOX", "sent": "Sent"},
        ),
        imap_password="pw",
    )
    write_notmuch_config(acct, accounts)
    service = AccountService(acct, accounts, store)

    def mail(folder: str, head: str) -> None:
        d = service.nm.mail_dir / folder
        for sub in ("cur", "new", "tmp"):
            (d / sub).mkdir(parents=True, exist_ok=True)
        raw = f"{head}\r\nSubject: s\r\nMessage-ID: <{uuid.uuid4().hex}@x>\r\n\r\nhi\r\n"
        (d / "cur" / f"{time.time_ns()}.{uuid.uuid4().hex}.h:2,S").write_bytes(raw.encode())

    for _ in range(3):
        mail("Sent", "From: Me <me@example.test>\r\nTo: Priya Natarajan <priya@lumen.test>")
    mail(
        "Sent", "From: Me <me@example.test>\r\nTo: Pritam <pritam@else.test>\r\nCc: me@example.test"
    )
    mail("INBOX", "From: Priority Alerts <alerts@prio.test>\r\nTo: me@example.test")
    mail("INBOX", "From: Spam Prince <prince@spam.test>\r\nTo: me@example.test")
    service.nm.new()
    reconcile(service.nm, acct, full=True)
    return service


def test_people_you_write_to_come_first(svc: AccountService) -> None:
    got = svc.addresses("pri")
    assert [a["address"] for a in got][:2] == ["priya@lumen.test", "pritam@else.test"]
    assert {"name": "Priority Alerts", "address": "alerts@prio.test"} in got
    assert "me@example.test" not in [a["address"] for a in got]  # never yourself


def test_the_whole_prefix_counts(svc: AccountService) -> None:
    assert [a["address"] for a in svc.addresses("priya@lum")] == ["priya@lumen.test"]
    assert svc.addresses("natarajan") == [
        {"name": "Priya Natarajan", "address": "priya@lumen.test"}
    ]


@pytest.mark.parametrize("hostile", ["", "a b", 'x" or from:*', "*", "(", "x" * 65])
def test_odd_input_is_not_a_query(svc: AccountService, hostile: str) -> None:
    assert svc.addresses(hostile) == []
