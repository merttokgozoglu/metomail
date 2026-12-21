"""XOAUTH2 on the wire (SMTP, IMAP), in mbsync's config, and in the sync worker."""

from __future__ import annotations

import base64
import imaplib
import shutil
import socket
import subprocess
import threading
import time
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest

from metomail import actions, imap, mbsync, oauth, smtp, sync
from metomail.accounts import Account, Accounts, Server
from metomail.credentials import Bearer, xoauth2
from metomail.service import AccountService
from metomail.settings import Settings
from metomail.store import Store
from tests.fake_google import FakeGoogle

GOOD = "good-token"


class FakeSMTP:
    """Just enough of an SMTP server that offers AUTH XOAUTH2, error challenge
    included (Google's documented behaviour for a refused token)."""

    def __init__(self, mechanisms: str = "XOAUTH2") -> None:
        self.mechanisms = mechanisms
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(4)
        self.lines: list[bytes] = []
        self.messages: list[bytes] = []
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    @property
    def port(self) -> int:
        return int(self.sock.getsockname()[1])

    def close(self) -> None:
        self.sock.close()

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn, conn.makefile("rwb") as f:
                self._session(f)

    def _session(self, f) -> None:  # type: ignore[no-untyped-def]
        def say(text: str) -> None:
            f.write(text.encode() + b"\r\n")
            f.flush()

        say("220 fake.test ESMTP")
        while line := f.readline():
            self.lines.append(line)
            verb = line.split(b" ", 1)[0].strip().upper()
            if verb in (b"EHLO", b"HELO"):
                say("250-fake.test")
                say(f"250 AUTH {self.mechanisms}")
            elif verb == b"AUTH":
                sent = base64.b64decode(line.split()[2])
                if sent == xoauth2("me@gmail.com", GOOD):
                    say("235 2.7.0 Accepted")
                else:
                    err = b'{"status":"400","schemes":"Bearer","scope":"https://mail.google.com/"}'
                    say("334 " + base64.b64encode(err).decode())
                    self.lines.append(f.readline())  # the client's (empty) reply
                    say("535-5.7.8 Username and Password not accepted.")
                    say("535 5.7.8 https://support.google.com/mail/?p=BadCredentials")
            elif verb in (b"MAIL", b"RCPT"):
                say("250 OK")
            elif verb == b"DATA":
                say("354 Go ahead")
                body = b""
                while (chunk := f.readline()) not in (b".\r\n", b""):
                    body += chunk
                self.messages.append(body)
                say("250 2.0.0 OK")
            elif verb == b"QUIT":
                say("221 bye")
                return
            else:
                say("502 unknown")


@pytest.fixture
def fake_smtp() -> Iterator[FakeSMTP]:
    server = FakeSMTP()
    yield server
    server.close()


def _server(fake: FakeSMTP) -> Server:
    return Server("127.0.0.1", fake.port, "none", "me@gmail.com")


def test_smtp_signs_in_with_xoauth2(fake_smtp: FakeSMTP) -> None:
    smtp.check(_server(fake_smtp), Bearer(GOOD))
    auth = [line for line in fake_smtp.lines if line.startswith(b"AUTH")]
    assert auth == [b"AUTH XOAUTH2 " + base64.b64encode(xoauth2("me@gmail.com", GOOD)) + b"\r\n"]


def test_a_refused_smtp_token_is_an_auth_error(fake_smtp: FakeSMTP) -> None:
    with pytest.raises(smtp.SendError) as err:
        smtp.check(_server(fake_smtp), Bearer("expired"))
    assert err.value.kind == "auth"
    assert "Sign in with Google again" in str(err.value)
    # SASL: the error challenge is answered with an empty line, not a retry.
    i = next(i for i, line in enumerate(fake_smtp.lines) if line.startswith(b"AUTH"))
    assert fake_smtp.lines[i + 1] == b"\r\n"


# --- accounts signed in with Google ---------------------------------------------------------


@pytest.fixture
def accounts(tmp_path: Path) -> Accounts:
    settings = Settings(data_dir=tmp_path / "data")
    settings.ensure_dirs()
    return Accounts(Store(settings.db_path), settings)


def _oauth_account(
    accounts: Accounts, google: FakeGoogle, token: oauth.Token | None, **kw: object
) -> Account:
    google.refresh_tokens.add("rt-1")
    grant = oauth.Grant("google", "cid-123456", "sec", google.url, "rt-1", "me@gmail.com")
    account = Account(
        id="me-gmail",
        email="me@gmail.com",
        imap=Server("imap.gmail.com", 993, "ssl", "me@gmail.com"),
        roles={"inbox": "INBOX"},
        prefix="",
        provider="gmail",
        auth="oauth",
        **kw,  # type: ignore[arg-type]
    )
    return accounts.save(account, grant=grant, token=token)


@pytest.fixture
def google_smtp(monkeypatch: pytest.MonkeyPatch, google: FakeGoogle, fake_smtp: FakeSMTP) -> None:
    """The fake SMTP server stands in for Google's (OAuth tokens go nowhere else)."""
    prov = replace(oauth.PROVIDERS["google"], smtp=("127.0.0.1", fake_smtp.port, "none"))
    monkeypatch.setitem(oauth.PROVIDERS, "google", prov)


@pytest.mark.usefixtures("google_smtp")
def test_sending_uses_a_refreshed_token(
    accounts: Accounts, google: FakeGoogle, fake_smtp: FakeSMTP
) -> None:
    google.access_token = GOOD
    account = _oauth_account(
        accounts, google, oauth.Token("stale", time.time() - 1), smtp=_server(fake_smtp)
    )
    smtp.send(account, accounts, smtp.Outgoing(to=["you@example.com"], subject="Hi", body="x"))
    assert len(fake_smtp.messages) == 1
    assert google.requests[0]["grant_type"] == "refresh_token"


@pytest.mark.usefixtures("google_smtp")
def test_sending_with_a_revoked_grant_is_an_auth_error(
    accounts: Accounts, google: FakeGoogle, fake_smtp: FakeSMTP
) -> None:
    account = _oauth_account(accounts, google, None, smtp=_server(fake_smtp))
    google.refresh_tokens.clear()
    with pytest.raises(smtp.SendError) as err:
        smtp.send(account, accounts, smtp.Outgoing(to=["you@example.com"], subject="Hi"))
    assert err.value.kind == "auth"
    assert fake_smtp.lines == []


def test_saving_a_password_or_a_grant_drops_the_other(
    accounts: Accounts, google: FakeGoogle
) -> None:
    account = _oauth_account(accounts, google, None)
    directory = accounts.dir(account.id)
    assert oauth.has_grant(directory) and not accounts.password_file(account.id).exists()
    accounts.save(account, imap_password="app-password")
    assert account.auth == "password" and not oauth.has_grant(directory)
    assert accounts.get(account.id).auth == "password"  # type: ignore[union-attr]
    with pytest.raises(ValueError):
        account.auth = "oauth"
        accounts.save(account)  # no grant on disk any more


# --- IMAP -----------------------------------------------------------------------------


class FakeImapConn:
    def __init__(self, caps: tuple[str, ...]):
        self.capabilities = caps
        self.answers: list[bytes] = []

    def authenticate(self, mechanism: str, callback):  # type: ignore[no-untyped-def]
        assert mechanism == "XOAUTH2"
        self.answers.append(callback(b""))
        self.answers.append(callback(b'{"status":"400","schemes":"Bearer"}'))
        raise imaplib.IMAP4.error("[AUTHENTICATIONFAILED] Invalid credentials (Failure)")


def test_imap_answers_the_error_challenge_with_an_empty_reply() -> None:
    conn = FakeImapConn(("IMAP4REV1", "AUTH=XOAUTH2"))
    with pytest.raises(imaplib.IMAP4.error):
        imap._authenticate_xoauth2(conn, "me@gmail.com", "tok")  # type: ignore[arg-type]
    assert conn.answers == [xoauth2("me@gmail.com", "tok"), b""]


def test_imap_without_xoauth2_is_refused_before_sending_a_token() -> None:
    conn = FakeImapConn(("IMAP4REV1", "AUTH=PLAIN"))
    with pytest.raises(imaplib.IMAP4.error):
        imap._authenticate_xoauth2(conn, "me@gmail.com", "tok")  # type: ignore[arg-type]
    assert conn.answers == []


# --- mbsync -----------------------------------------------------------------------------


def test_mbsync_config_asks_for_xoauth2_and_a_fresh_token(
    accounts: Accounts, google: FakeGoogle
) -> None:
    account = _oauth_account(accounts, google, oauth.Token("cached-token", time.time() + 3000))
    text = mbsync.render(account, accounts)
    assert "AuthMechs XOAUTH2" in text and "AuthMechs LOGIN" not in text
    assert "cached-token" not in text and "rt-1" not in text
    command = mbsync.pass_cmd(account, accounts)
    assert "-m metomail oauth-token" in command and "cat " not in command
    # What mbsync would run (through sh): prints the token and nothing else.
    out = subprocess.run(["sh", "-c", command], capture_output=True, text=True, timeout=60)
    assert (out.returncode, out.stdout, out.stderr) == (0, "cached-token\n", "")


@pytest.mark.parametrize(
    "line",
    [
        # isync 1.5.1 + XOAUTH2 plugin, Dovecot refusing the token (measured 2026-12-07)
        "Error: IMAP wants more steps despite successful SASL authentication.",
        "Skipping account me-gmail, PassCmd exited with status 2",
        "IMAP command 'AUTHENTICATE XOAUTH2 <authdata>' returned an error: NO "
        "[AUTHENTICATIONFAILED] Invalid credentials (Failure)",
    ],
)
def test_refused_tokens_are_auth_errors(line: str) -> None:
    assert mbsync.parse_line(line).kind == "auth_error"


def test_a_missing_sasl_plugin_is_recognised() -> None:
    line = "IMAP error: selected SASL mechanism(s) not available;"
    assert mbsync.parse_line(line).kind == "sasl_missing"


# --- the sync worker ------------------------------------------------------------------


@pytest.fixture
def worker(accounts: Accounts, google: FakeGoogle) -> sync.AccountWorker:
    account = _oauth_account(accounts, google, None)
    return sync.AccountWorker(AccountService(account, accounts, accounts.store), interval=0)


needs_notmuch = pytest.mark.skipif(not shutil.which("notmuch"), reason="needs notmuch")


@needs_notmuch
def test_a_revoked_grant_shows_as_an_auth_error_without_running_mbsync(
    monkeypatch: pytest.MonkeyPatch, worker: sync.AccountWorker, google: FakeGoogle
) -> None:
    google.refresh_tokens.clear()

    def mbsync_must_not_run(*a: object, **kw: object) -> int:
        raise AssertionError("mbsync ran without a token")

    monkeypatch.setattr(mbsync, "run", mbsync_must_not_run)
    worker.sync()
    assert worker.status.state == "error"
    assert worker.status.error_kind == "auth"
    assert "Sign in with Google again" in worker.status.error


@needs_notmuch
def test_google_unreachable_is_not_an_auth_error(
    monkeypatch: pytest.MonkeyPatch, worker: sync.AccountWorker, google: FakeGoogle
) -> None:
    google.fail = (503, {"error": "backendError"})
    monkeypatch.setattr(mbsync, "run", lambda *a, **kw: 0)
    worker.sync()
    assert (worker.status.state, worker.status.error_kind) == ("error", "server")


@needs_notmuch
@pytest.mark.parametrize(
    ("line", "kind", "says"),
    [
        (
            "Error: IMAP wants more steps despite successful SASL authentication.",
            "auth",
            "Sign in with Google again",
        ),
        ("IMAP error: selected SASL mechanism(s) not available;", "server", "kdexoauth2"),
    ],
)
def test_mbsync_failures_name_the_cause(
    monkeypatch: pytest.MonkeyPatch, worker: sync.AccountWorker, line: str, kind: str, says: str
) -> None:
    def fake_run(config, group, on_event, timeout=0, ops=(), on_start=None):  # type: ignore[no-untyped-def]
        on_event(mbsync.parse_line(line))
        return 134

    monkeypatch.setattr(mbsync, "run", fake_run)
    worker.sync()
    assert worker.status.error_kind == kind
    assert says in worker.status.error


def test_queued_changes_wait_while_there_is_no_token(
    worker: sync.AccountWorker, google: FakeGoogle
) -> None:
    google.refresh_tokens.clear()
    store = worker.svc.store
    store.enqueue_op("me-gmail", "move", {"ids": ["a@b"], "dest": "x", "sources": ["INBOX"]})
    assert actions.run_pending(worker.svc) == (0, 0)
    (op,) = store.pending_ops("me-gmail")
    assert op["attempts"] == 0


# --- from the independent review (2026-12-07) ----------------------------------------


def test_smtp_without_xoauth2_never_receives_the_token() -> None:
    relay = FakeSMTP(mechanisms="PLAIN LOGIN")
    try:
        with pytest.raises(smtp.SendError) as err:
            smtp.check(_server(relay), Bearer(GOOD))
        assert err.value.kind == "auth"
        assert "XOAUTH2" in str(err.value)
        assert not [line for line in relay.lines if line.startswith(b"AUTH")]
    finally:
        relay.close()


def test_an_oauth_account_must_use_googles_servers(accounts: Accounts, google: FakeGoogle) -> None:
    from metomail.accounts import AccountError

    for imap_server in (
        Server("imap.example.net", 993, "ssl", "me@gmail.com"),
        Server("imap.gmail.com", 143, "none", "me@gmail.com"),
    ):
        with pytest.raises(AccountError):
            Account(
                id="x", email="me@gmail.com", imap=imap_server, provider="gmail", auth="oauth"
            ).validate()
    Account(
        id="x",
        email="me@gmail.com",
        imap=Server("imap.gmail.com", 993, "ssl", "me@gmail.com"),
        smtp=Server("smtp.gmail.com", 587, "starttls", "me@gmail.com"),
        provider="gmail",
        auth="oauth",
    ).validate()


def test_queued_changes_wait_while_the_password_file_is_missing(
    accounts: Accounts, tmp_path: Path
) -> None:
    """E.g. between a switch to Google sign-in deleting it and the service
    being replaced: not an op failure, which would use up its retries."""
    account = accounts.save(
        Account(
            id="pw",
            email="pw@example.com",
            imap=Server("imap.example.com", 993, "ssl", "pw"),
            roles={"inbox": "INBOX"},
            prefix="",
        ),
        imap_password="pw",
    )
    svc = AccountService(account, accounts, accounts.store)
    accounts.password_file("pw").unlink()
    accounts.store.enqueue_op("pw", "move", {"ids": ["a@b"], "dest": "x", "sources": ["INBOX"]})
    assert actions.run_pending(svc) == (0, 0)
    (op,) = accounts.store.pending_ops("pw")
    assert op["attempts"] == 0


@pytest.mark.parametrize(
    ("line", "kind"),
    [
        ("Skipping account me-gmail, PassCmd exited with status 2", "auth_error"),
        ("Skipping account me-gmail, PassCmd exited with status 1", "credential_error"),
    ],
)
def test_passcmd_exit_status_tells_auth_from_other_failures(line: str, kind: str) -> None:
    assert mbsync.parse_line(line).kind == kind


@needs_notmuch
def test_a_failing_passcmd_that_is_not_about_the_grant_is_not_an_auth_error(
    monkeypatch: pytest.MonkeyPatch, worker: sync.AccountWorker, google: FakeGoogle
) -> None:
    google.access_token = "fresh"

    def fake_run(config, group, on_event, timeout=0, ops=(), on_start=None):  # type: ignore[no-untyped-def]
        on_event(mbsync.parse_line("Skipping account me-gmail, PassCmd exited with status 1"))
        return 1

    monkeypatch.setattr(mbsync, "run", fake_run)
    worker.sync()
    assert worker.status.error_kind == "server"


class FakeIMAP:
    """Greets, answers CAPABILITY, then does ``on_auth`` to AUTHENTICATE."""

    def __init__(self, caps: str, on_auth: str) -> None:
        self.caps, self.on_auth = caps, on_auth
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(2)
        self.received: list[bytes] = []
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        try:
            conn, _ = self.sock.accept()
        except OSError:
            return
        with conn, conn.makefile("rwb") as f:
            f.write(b"* OK ready\r\n")
            f.flush()
            while line := f.readline():
                self.received.append(line)
                tag, _, rest = line.decode().strip().partition(" ")
                if rest.upper().startswith("CAPABILITY"):
                    f.write(f"* CAPABILITY {self.caps}\r\n{tag} OK done\r\n".encode())
                elif rest.upper().startswith("AUTHENTICATE"):
                    if self.on_auth == "drop":
                        return
                    f.write(f"{tag} NO [AUTHENTICATIONFAILED] no\r\n".encode())
                elif rest.upper().startswith("LOGOUT"):
                    f.write(f"* BYE\r\n{tag} OK bye\r\n".encode())
                    f.flush()
                    return
                else:
                    f.write(f"{tag} BAD what\r\n".encode())
                f.flush()

    def server(self) -> Server:
        return Server("127.0.0.1", int(self.sock.getsockname()[1]), "none", "me@gmail.com")


def test_imap_without_xoauth2_says_so() -> None:
    fake = FakeIMAP("IMAP4rev1 AUTH=PLAIN", on_auth="no")
    with pytest.raises(imap.ImapError) as err:
        imap.connect(fake.server(), Bearer("tok"))
    assert err.value.kind == "protocol"
    assert "XOAUTH2" in str(err.value)
    assert not [line for line in fake.received if b"AUTHENTICATE" in line]


def test_a_dropped_connection_is_not_a_refused_token() -> None:
    fake = FakeIMAP("IMAP4rev1 AUTH=XOAUTH2", on_auth="drop")
    with pytest.raises(imap.ImapError) as err:
        imap.connect(fake.server(), Bearer("tok"))
    assert err.value.kind == "network"
