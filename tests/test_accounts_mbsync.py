from __future__ import annotations

import stat
from pathlib import Path

import pytest

from metomail import mbsync, providers
from metomail.accounts import Account, AccountError, Accounts, Server, slugify
from metomail.maildir import write_notmuch_config
from metomail.settings import Settings
from metomail.store import Store


@pytest.fixture
def accounts(tmp_path: Path) -> Accounts:
    settings = Settings(data_dir=tmp_path / "data")
    settings.ensure_dirs()
    return Accounts(Store(settings.db_path), settings)


def make(id_: str = "alice-example", **kw) -> Account:
    base = dict(
        id=id_,
        email="alice@example.com",
        imap=Server("imap.example.com", 993, "ssl", "alice@example.com"),
        smtp=Server("smtp.example.com", 465, "ssl", "alice@example.com"),
        roles={
            "inbox": "INBOX",
            "sent": "Sent",
            "drafts": "Drafts",
            "trash": "Trash",
            "spam": "Junk",
            "archive": "Archive",
        },
    )
    base.update(kw)
    return Account(**base)


def test_slugify() -> None:
    assert slugify("Alice.Smith+tag@Example.com") == "alice-smith-tag-example"
    assert slugify("@") == "account"


def test_save_writes_private_password_files(accounts: Accounts) -> None:
    acct = accounts.save(make(), imap_password="pw1", smtp_password="pw2")
    pw = accounts.password_file(acct.id)
    assert pw.read_text() == "pw1"
    assert stat.S_IMODE(pw.stat().st_mode) == 0o600
    assert accounts.password(acct.id, "smtp") == "pw2"
    assert accounts.get(acct.id) == acct
    assert "pw1" not in str(acct.public())


def test_smtp_password_defaults_to_imap(accounts: Accounts) -> None:
    accounts.save(make(), imap_password="same")
    assert accounts.password("alice-example", "smtp") == "same"


def test_new_account_needs_a_password(accounts: Accounts) -> None:
    with pytest.raises(AccountError):
        accounts.save(make())


@pytest.mark.parametrize(
    "patch",
    [
        {"email": "not-an-email"},
        {"id": "Bad Id"},
        {"name": "two\nlines"},
        {"imap": Server("bad host", 993, "ssl", "u")},
        {"imap": Server("h.example", 0, "ssl", "u")},
        {"roles": {"inbox": 'IN"BOX'}},
    ],
)
def test_validation(accounts: Accounts, patch: dict) -> None:
    with pytest.raises(AccountError):
        accounts.save(make(**patch), imap_password="pw")


def test_ids_are_unique(accounts: Accounts) -> None:
    accounts.save(make(id_=accounts.new_id("alice@example.com")), imap_password="pw")
    assert accounts.new_id("alice@example.com") == "alice-example-2"


def test_delete_can_keep_mail(accounts: Accounts) -> None:
    account = accounts.save(make(), imap_password="pw")
    mail = accounts.mail_dir("alice-example")
    (mail / "INBOX").mkdir(parents=True)
    accounts.delete(account)
    assert mail.exists()
    assert not accounts.dir("alice-example").exists()
    assert accounts.all() == []


def test_mbsync_config_for_folders_topology(accounts: Accounts) -> None:
    acct = accounts.save(make(), imap_password="pw")
    text = mbsync.render(acct, accounts, pipeline_depth=7)
    assert "PassCmd" in text and "pw" not in text.replace("PassCmd", "").replace("password", "")
    assert f"{mbsync.tls_keyword()} IMAPS" in text
    assert "PipelineDepth 7" in text
    assert 'Patterns "INBOX" "Sent" "Drafts"' in text
    assert 'Patterns * !"INBOX" !"Sent" !"Drafts"' in text
    assert text.index("Channel alice-example-priority") < text.index("Channel alice-example-rest")
    path = mbsync.write_config(acct, accounts)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_mbsync_config_for_gmail(accounts: Accounts) -> None:
    acct = accounts.save(
        make(
            topology="allmail",
            roles={
                "inbox": "INBOX",
                "sent": "[Gmail]/Sent Mail",
                "drafts": "[Gmail]/Drafts",
                "trash": "[Gmail]/Trash",
                "spam": "[Gmail]/Spam",
                "all": "[Gmail]/All Mail",
            },
        ),
        imap_password="pw",
    )
    text = mbsync.render(acct, accounts)
    assert '"[Gmail]/All Mail"' in text
    assert "Patterns *" not in text  # never mirror every label folder
    # The Inbox is a label in Gmail; mirroring INBOX would download it twice.
    assert '"INBOX"' not in text


def test_gmail_first_download_mirrors_inbox_first(accounts: Accounts) -> None:
    from metomail.gmail import begin_first_download

    acct = accounts.save(
        make(
            topology="allmail",
            roles={"inbox": "INBOX", "sent": "[Gmail]/Sent Mail", "all": "[Gmail]/All Mail"},
        ),
        imap_password="pw",
    )
    mail_dir = accounts.mail_dir(acct.id)
    all_mail = mail_dir / "[Gmail]" / "All Mail"
    all_mail.mkdir(parents=True)
    (all_mail / ".mbsyncstate").write_text("FarUidValidity 1\n")
    begin_first_download(acct, mail_dir)  # All Mail synced before: no mirror
    assert '"INBOX"' not in mbsync.render(acct, accounts)
    (all_mail / ".mbsyncstate").unlink()
    begin_first_download(acct, mail_dir)  # never synced: INBOX goes first
    priority = mbsync.render(acct, accounts).split("Channel alice-example-priority")[1]
    assert priority.split("\n")[3] == 'Patterns "INBOX" "[Gmail]/Sent Mail"'


def test_plaintext_servers_name_the_mechanism(accounts: Accounts) -> None:
    acct = accounts.save(make(imap=Server("localhost", 143, "none", "u")), imap_password="pw")
    assert "AuthMechs LOGIN" in mbsync.render(acct, accounts)


def test_mbsync_output_parsing() -> None:
    assert mbsync.parse_line("Channel alice-rest").kind == "channel"
    assert mbsync.parse_line("Opening far side box Archive...").value == "Archive"
    assert mbsync.parse_line("far side: 120 messages, 3 recent").count == 120
    assert (
        mbsync.parse_line("IMAP command 'LOGIN' returned an error: NO [AUTHENTICATIONFAILED]").kind
        == "auth_error"
    )
    assert (
        mbsync.parse_line("NO [OVERQUOTA] Account exceeded command or bandwidth limits").kind
        == "rate_limit"
    )


def test_folder_names_on_disk_and_on_the_server() -> None:
    dotted = make(separator=".")
    courier = make(separator=".", prefix="INBOX.")
    for acct, server, local in (
        (dotted, "INBOX.Sent", "INBOX/Sent"),
        (dotted, "Work.2024", "Work/2024"),
        (courier, "INBOX.Sent", "Sent"),
        (courier, "INBOX.Work.2024", "Work/2024"),
        (courier, "INBOX", "INBOX"),
        (make(), "Work/2024", "Work/2024"),
    ):
        assert mbsync.local_folder(acct, server) == local
        assert mbsync.server_folder(acct, local) == server
    assert mbsync.local_folder(dotted, "inbox") == "INBOX"
    # A new folder goes below INBOX on disk only when no namespace says so.
    dotted.roles = courier.roles = {"inbox": "INBOX", "sent": "INBOX.Sent"}
    assert mbsync.nested_under_inbox(dotted) and not mbsync.nested_under_inbox(courier)


def test_a_virtual_folder_synced_before_goes_on(accounts: Accounts) -> None:
    """Its copies here would otherwise stay as they were for good."""
    acct = accounts.save(
        make(roles={"inbox": "INBOX", "important": "&ANY-nemli", "flagged": "Starred"}),
        imap_password="pw",
    )
    mail_dir = accounts.mail_dir(acct.id)
    name = mbsync.local_folder(acct, "&ANY-nemli")
    text = mbsync.render(acct, accounts)
    assert f'!"{name}"' in text and '!"Starred"' in text
    (mail_dir / name).mkdir(parents=True)
    (mail_dir / name / mbsync.STATE).touch()
    text = mbsync.render(acct, accounts)
    assert f'!"{name}"' not in text and '!"Starred"' in text


def test_the_folder_an_mbsync_error_is_about() -> None:
    for line, folder in (
        (
            "Error: channel a, far side box INBOX: Unable to recover from UIDVALIDITY change.",
            "INBOX",
        ),
        ("Error: channel a: near side box Müşteri/2024 cannot be opened anymore.", "Müşteri/2024"),
        (
            "Error: channel a, far side box INBOX (at UID 1): UIDVALIDITY genuinely changed.",
            "INBOX",
        ),
        (
            "Error: channel a: far side box Cloud Providers cannot be opened anymore.",
            "Cloud Providers",
        ),
        ("Socket error: secure read: timeout", None),
    ):
        assert mbsync.failed_folder(line) == folder


def test_an_account_from_before_has_no_prefix_yet() -> None:
    data = make().to_dict()
    del data["prefix"]
    assert Account.from_dict(data).prefix is None


def test_notmuch_config(accounts: Accounts) -> None:
    acct = accounts.save(make(name="Alice"), imap_password="pw")
    text = write_notmuch_config(acct, accounts).read_text()
    assert f"path={accounts.mail_dir(acct.id)}" in text
    assert "primary_email=alice@example.com" in text
    assert "exclude_tags=deleted;spam;" in text
    assert "synchronize_flags=true" in text


def test_provider_presets() -> None:
    gmail = providers.suggest("someone@gmail.com")
    assert gmail["provider"] == "gmail" and gmail["known"]
    assert gmail["imap"]["host"] == "imap.gmail.com"
    outlook = providers.suggest("x@outlook.com")
    assert outlook["supported"] is False
    other = providers.suggest("me@my-domain.org")
    assert other["known"] is False and other["imap"]["host"] == "imap.my-domain.org"
    assert providers.candidates("me@my-domain.org")[0].host == "imap.my-domain.org"


def test_virtual_folders_are_not_mirrored(accounts: Accounts) -> None:
    acct = accounts.save(
        make(
            roles={
                "inbox": "INBOX",
                "sent": "Sent",
                "all": "Virtual/All",
                "flagged": "Virtual/Flagged",
            }
        ),
        imap_password="pw",
    )
    text = mbsync.render(acct, accounts)
    assert '!"Virtual/All"' in text and '!"Virtual/Flagged"' in text


def test_tls_keyword_follows_the_installed_isync(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mbsync, "version", lambda: (1, 4))
    assert mbsync.tls_keyword() == "SSLType"
    monkeypatch.setattr(mbsync, "version", lambda: (1, 5))
    assert mbsync.tls_keyword() == "TLSType"


# What isync 1.5.1 printed, measured against Dovecot on 2026-12-07; only
# mbsync's own reports may be classified, never names it prints.
@pytest.mark.parametrize(
    ("line", "kind"),
    [
        (
            "IMAP command 'LOGIN <user> <pass>' returned an error: "
            "[AUTHENTICATIONFAILED] Authentication failed.",
            "auth_error",
        ),
        (
            "Error: Cannot resolve server 'no-such-host.invalid': Name or service not known",
            "connect_error",
        ),
        ("Cannot connect to dovecot (172.25.0.2:1): Connection refused", "connect_error"),
        ("No working address found for dovecot", "connect_error"),
        (
            "Cannot open config file '/data/accounts/a/mbsyncrc': Permission denied",
            "config_error",
        ),
        (
            "Socket error: secure connect to dovecot (172.25.0.2:143): "
            "error:0A00010B:SSL routines::wrong version number",
            "connect_error",
        ),
        (
            "IMAP command 'SELECT \"Lists\"' returned an error: NO [OVERQUOTA] "
            "Account exceeded command or bandwidth limits",
            "rate_limit",
        ),
        ("*** IMAP Warning *** Password is being sent in the clear", "line"),
        # Names: folders, the account, paths. Never errors.
        ("Opening far side box Budget exceeded...", "folder"),
        ("Opening near side box Too many cooks...", "line"),
        ("Opening far side box Alerts/Login failed...", "folder"),
        ("Opening far side box Invalid credentials...", "folder"),
        ("Channel throttle-test-priority", "channel"),
        ("Reading configuration file /data/accounts/x-exceeded/mbsyncrc", "line"),
        # A folder named like an error inside a failing command: only the
        # server's answer counts.
        (
            "IMAP command 'SELECT \"Login failed\"' returned an error: NO Mailbox busy",
            "error",
        ),
    ],
)
def test_only_mbsync_reports_are_classified(line: str, kind: str) -> None:
    assert mbsync.parse_line(line).kind == kind


def test_password_accounts_always_log_in_with_a_password(accounts: Accounts) -> None:
    """With Cyrus SASL's XOAUTH2 plugin installed (for Google sign-in), an
    mbsyncrc that names no mechanism let isync pick XOAUTH2 whenever the
    server offered it, and send the app password as a token: Gmail refused,
    sync stopped (live, 2026-12-07; measured with mbsync --list)."""
    acct = accounts.save(make(imap=Server("imap.gmail.com", 993, "ssl", "me")), imap_password="pw")
    text = mbsync.render(acct, accounts)
    assert "AuthMechs LOGIN" in text and "XOAUTH2" not in text
