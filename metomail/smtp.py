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
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import formatdate, getaddresses, make_msgid

from metomail.accounts import Account, Accounts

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


def send(account: Account, accounts: Accounts, out: Outgoing) -> EmailMessage:
    out.validate()
    if account.smtp is None:
        raise SendError("This account has no SMTP server configured", "config")
    msg = build(account, out)
    recipients = out.to + out.cc + out.bcc
    server = account.smtp
    password = accounts.password(account.id, "smtp")
    context = ssl.create_default_context()
    try:
        conn: smtplib.SMTP
        if server.security == "ssl":
            conn = smtplib.SMTP_SSL(server.host, server.port, timeout=30, context=context)
        else:
            conn = smtplib.SMTP(server.host, server.port, timeout=30)
            if server.security == "starttls":
                conn.starttls(context=context)
        try:
            if server.username:
                conn.login(server.username, password)
            conn.send_message(msg, from_addr=account.email, to_addrs=recipients)
        finally:
            with contextlib.suppress(smtplib.SMTPException):
                conn.quit()
    except smtplib.SMTPAuthenticationError as exc:
        raise SendError("The SMTP server rejected the login", "auth") from exc
    except smtplib.SMTPRecipientsRefused as exc:
        raise SendError(
            "The server refused the recipients: " + ", ".join(exc.recipients), "input"
        ) from exc
    except ssl.SSLError as exc:
        raise SendError(f"TLS error talking to {server.host}: {exc.reason or exc}", "tls") from exc
    except (TimeoutError, smtplib.SMTPException, OSError) as exc:
        raise SendError(f"Could not send through {server.host}: {exc}", "network") from exc

    return msg
