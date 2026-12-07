"""Sending mail as an account.

The message is built with the stdlib ``email`` package and sent over SMTP
with TLS verification always on. Filing a copy in Sent is done by the caller,
on the server, through the account's queue (see Actions.queue_append).
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import smtplib
import ssl
from collections.abc import Iterator
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import formatdate, getaddresses, make_msgid

from metomail.accounts import Account, Accounts, Server
from metomail.credentials import Bearer, Credential, as_credential, xoauth2
from metomail.imap import socket_timeout, upload_timeout
from metomail.oauth import OAuthError

log = logging.getLogger("metomail.smtp")

MAX_ATTACHMENTS = 25 * 1024 * 1024
_MSGID_RE = re.compile(r"^<[^\s<>]+@[^\s<>]+>$")
_ADDR_RE = re.compile(r"^[^@\s<>\"(),;:]+@[^@\s<>\"(),;:]+\.[^@\s<>\"(),;:]+$")


class SendError(Exception):
    def __init__(self, message: str, kind: str = "error"):
        super().__init__(message)
        self.kind = kind


@dataclass
class Outgoing:
    to: list[str]
    subject: str = ""
    body: str = ""
    cc: list[str] = field(default_factory=list)
    bcc: list[str] = field(default_factory=list)
    in_reply_to: str | None = None
    references: str | None = None
    attachments: list[tuple[str, bytes, str]] = field(default_factory=list)

    def validate(self) -> None:
        if not self.to:
            raise SendError("Add at least one recipient", "input")
        for header in ("subject",):
            if any(c in getattr(self, header) for c in "\r\n"):
                raise SendError("The subject must be a single line", "input")
        for addr in self.to + self.cc + self.bcc:
            if not _ADDR_RE.match(addr) or len(addr) > 254:
                raise SendError(f"Not a valid email address: {addr}", "input")
        if self.in_reply_to and not _MSGID_RE.match(self.in_reply_to):
            raise SendError("Invalid In-Reply-To header", "input")
        if self.references and not all(_MSGID_RE.match(r) for r in self.references.split()):
            raise SendError("Invalid References header", "input")
        if sum(len(data) for _, data, _ in self.attachments) > MAX_ATTACHMENTS:
            raise SendError("Attachments are larger than 25 MB in total", "input")


def parse_addresses(value: str | list[str]) -> list[str]:
    items = value if isinstance(value, list) else [value]
    return [addr for _, addr in getaddresses(items) if addr]


def build(account: Account, out: Outgoing) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = account.from_header
    msg["To"] = ", ".join(out.to)
    if out.cc:
        msg["Cc"] = ", ".join(out.cc)
    msg["Subject"] = out.subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=account.email.rpartition("@")[2] or "metomail")
    if out.in_reply_to:
        msg["In-Reply-To"] = out.in_reply_to
    if out.references:
        msg["References"] = out.references
    msg["User-Agent"] = "metomail"
    msg.set_content(out.body or "")
    for filename, data, ctype in out.attachments:
        maintype, _, subtype = (ctype or "").partition("/")
        if not maintype or not subtype or "\n" in ctype:
            maintype, subtype = "application", "octet-stream"
        msg.add_attachment(
            data,
            maintype=maintype,
            subtype=subtype,
            filename=os.path.basename(filename) or "attachment",
        )
    return msg


def authenticate(conn: smtplib.SMTP, username: str, password: str | Credential) -> None:
    """Log in with a password, or with SASL XOAUTH2 for a ``Bearer`` token."""
    credential = as_credential(password)
    if isinstance(credential, Bearer):
        conn.ehlo_or_helo_if_needed()
        offered = str(conn.esmtp_features.get("auth", "")).upper().split()
        if "XOAUTH2" not in offered:
            # Never hand a token to a server that did not ask for one.
            raise smtplib.SMTPNotSupportedError("The SMTP server does not offer XOAUTH2 sign-in")
        initial = xoauth2(username, credential.token).decode()
        sent = False

        def answer(challenge: bytes | None = None) -> str:
            nonlocal sent
            if not sent:
                sent = True
                return initial
            # The server's error report (base64 JSON) wants an empty reply.
            return ""

        conn.auth("XOAUTH2", answer, initial_response_ok=True)
    elif username:
        conn.login(username, credential.value)


@contextlib.contextmanager
def session(
    server: Server, password: str | Credential, timeout: int = 30
) -> Iterator[smtplib.SMTP]:
    """An authenticated SMTP connection; smtplib's exceptions pass through."""
    context = ssl.create_default_context()
    conn: smtplib.SMTP
    if server.security == "ssl":
        conn = smtplib.SMTP_SSL(server.host, server.port, timeout=timeout, context=context)
    else:
        conn = smtplib.SMTP(server.host, server.port, timeout=timeout)
    try:
        if server.security == "starttls":
            conn.starttls(context=context)
        authenticate(conn, server.username, password)
        yield conn
    finally:
        with contextlib.suppress(smtplib.SMTPException, OSError):
            conn.quit()


def _auth_message(password: str | Credential) -> str:
    if isinstance(password, Bearer):
        return "The SMTP server refused the sign-in token. Sign in with Google again."
    return "The SMTP server rejected the login"


def check(server: Server, password: str | Credential) -> None:
    """Log in and out, raising SendError on failure (used when an account is added)."""
    try:
        with session(server, password, timeout=20):
            pass
    except smtplib.SMTPAuthenticationError as exc:
        raise SendError(_auth_message(password), "auth") from exc
    except smtplib.SMTPNotSupportedError as exc:
        raise SendError(str(exc), "auth") from exc
    except ssl.SSLError as exc:
        raise SendError(f"SMTP TLS error: {exc.reason or exc}", "tls") from exc
    except (TimeoutError, smtplib.SMTPException, OSError) as exc:
        raise SendError(f"Cannot reach the SMTP server: {exc}", "network") from exc


def send(account: Account, accounts: Accounts, out: Outgoing) -> EmailMessage:
    out.validate()
    if account.smtp is None:
        raise SendError("This account has no SMTP server configured", "config")
    msg = build(account, out)
    recipients = out.to + out.cc + out.bcc
    server = account.smtp
    try:
        credential = accounts.credential(account, "smtp")
    except OAuthError as exc:
        raise SendError(str(exc), "auth" if exc.kind == "auth" else "network") from exc
    try:
        with session(server, credential) as conn:
            size = len(msg.as_bytes())
            with socket_timeout(getattr(conn, "sock", None), upload_timeout(size)):
                conn.send_message(msg, from_addr=account.email, to_addrs=recipients)
    except smtplib.SMTPAuthenticationError as exc:
        raise SendError(_auth_message(credential), "auth") from exc
    except smtplib.SMTPNotSupportedError as exc:
        raise SendError(str(exc), "auth") from exc
    except smtplib.SMTPRecipientsRefused as exc:
        raise SendError(
            "The server refused the recipients: " + ", ".join(exc.recipients), "input"
        ) from exc
    except ssl.SSLError as exc:
        raise SendError(f"TLS error talking to {server.host}: {exc.reason or exc}", "tls") from exc
    except (TimeoutError, smtplib.SMTPException, OSError) as exc:
        raise SendError(f"Could not send through {server.host}: {exc}", "network") from exc

    return msg
