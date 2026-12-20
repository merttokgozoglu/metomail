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
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass, field
from email import message_from_bytes, policy
from email.message import EmailMessage
from email.utils import formataddr, formatdate, getaddresses, make_msgid

from metomail.accounts import Account, Accounts, Server
from metomail.credentials import Bearer, Credential, as_credential, xoauth2
from metomail.imap import upload_timeout
from metomail.oauth import OAuthError

log = logging.getLogger("metomail.smtp")

MAX_ATTACHMENTS = 25 * 1024 * 1024
MAX_REQUEST = 32 * 1024 * 1024  # a whole send request (app.py's limit)
_MSGID_RE = re.compile(r"^<[^\s<>]+@[^\s<>]+>$")
_ADDR_RE = re.compile(r"^[^@\s<>\"(),;:]+@[^@\s<>\"(),;:]+\.[^@\s<>\"(),;:]+$")
# "Name <address>" with no other angle brackets: one recipient, whatever the
# name holds ("bob@x.com", "x@acme via Helpdesk", "Bob [Sales]").
_ANGLE_RE = re.compile(r"^[^<>]*<([^<>]*)>\s*$")
_IDNA_DEVIATIONS = frozenset("\u00df\u1e9e\u03c2\u200c\u200d")  # ß ẞ ς ZWNJ ZWJ
# RFC 5321 4.5.3.2: a client waits up to 5 minutes for MAIL and RCPT and 10
# for the reply to the end of the message, while the server scans it. Giving
# up after 20 seconds reported a failure for a message the server then
# delivered, and the retry delivered it twice.
TRANSACTION_TIMEOUT = 600.0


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
    # Display names for the headers, by lower-case address ("Doe, John").
    names: dict[str, str] = field(default_factory=dict)

    def header(self, addresses: list[str]) -> str:
        """A To, Cc or Bcc header: each address with its name, if it has one."""
        return ", ".join(
            formataddr((name, a), charset="utf-8") if (name := self.names.get(a.lower())) else a
            for a in addresses
        )

    def validate(self, draft: bool = False) -> None:
        """Refuse what cannot be sent; a draft may still lack recipients."""
        if not self.to and not draft:
            raise SendError("Add at least one recipient", "input")
        # Any line break the email package knows (also U+2028, NEL, a vertical
        # tab, which a replied-to subject can carry unseen): it raised a
        # ValueError while building, a 500 (round-5 review).
        if self.subject and self.subject.splitlines() != [self.subject]:
            raise SendError("The subject must be a single line", "input")
        for addr in self.to + self.cc + self.bcc:
            if not _ADDR_RE.match(addr) or len(addr) > 254:
                raise SendError(f"Not a valid email address: {addr}", "input")
            if not addr.isascii():
                raise SendError(
                    f"Addresses with accented letters before the @ are not supported yet: {addr}",
                    "input",
                )
        if self.in_reply_to and not _MSGID_RE.match(self.in_reply_to):
            raise SendError("Invalid In-Reply-To header", "input")
        if self.references and not all(_MSGID_RE.match(r) for r in self.references.split()):
            raise SendError("Invalid References header", "input")
        if sum(len(data) for _, data, _ in self.attachments) > MAX_ATTACHMENTS:
            raise SendError("Attachments are larger than 25 MB in total", "input")


def parse_recipients(value: object) -> list[tuple[str, str]]:
    """The (display name, address) pairs in a recipient field: a list of
    entries, one per person.

    An entry that cannot be read is an error, never skipped: a strict parser
    used to return nothing for a whole Cc or Bcc list when one display name
    held an @ or brackets, and the message went out without them."""
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise SendError("Recipients must be a list of addresses", "input")
    out: list[tuple[str, str]] = []
    for entry in (v.strip() for v in value):
        if not entry:
            continue
        angle = _ANGLE_RE.match(entry)
        found = (
            [(_unquote(entry[: entry.index("<")]), angle.group(1).strip())]
            if angle
            else getaddresses([entry])
        )
        if not found or not all(a for _, a in found):
            raise SendError(f"Not a valid email address: {entry[:120]}", "input")
        out.extend((_display_name(n, a), _ascii_domain(a)) for n, a in found)
    return out


def parse_addresses(value: object) -> list[str]:
    """The addresses in a recipient field (see parse_recipients)."""
    return [a for _, a in parse_recipients(value)]


def _unquote(name: str) -> str:
    name = name.strip()
    if len(name) > 1 and name[0] == name[-1] == '"':
        name = re.sub(r"\\(.)", r"\1", name[1:-1])
    return name


def _display_name(name: str, addr: str) -> str:
    """A name fit for a header: one line, no control characters, not the
    address again."""
    name = "".join(" " if unicodedata.category(c) in ("Cc", "Zl", "Zp") else c for c in name)
    name = " ".join(name.split())[:200]
    return "" if name.strip('"').lower() == addr.lower() else name


def _ascii_domain(addr: str) -> str:
    """``addr`` with an internationalised domain in its ASCII (IDNA) form."""
    local, at, domain = addr.rpartition("@")
    if not at or domain.isascii():
        return addr
    # Python's codec is IDNA 2003. Where it and IDNA 2008 (what registries
    # use) turn a valid name into another valid name is these: "ß" and "ς"
    # are mapped away (straße.de would go to strasse.de, another domain) and
    # the joiners dropped (UTS 46 "deviation" characters). Other differences
    # (letters newer than Unicode 3.2, some right-to-left labels) give a
    # refusal or a name nobody can register: a bounce, never a stranger.
    if any(c in _IDNA_DEVIATIONS for c in domain):
        raise SendError(f"Sending to this domain is not supported yet: {domain}", "input")
    try:
        return f"{local}@{domain.encode('idna').decode('ascii')}"
    except UnicodeError as exc:
        raise SendError(f"Not a valid email address: {addr}", "input") from exc


def build(account: Account, out: Outgoing) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = account.from_header
    # Names went missing here: "Doe, John" was sent as john@acme.example.
    if out.to:  # always, except in a draft that has no recipients yet
        msg["To"] = out.header(out.to)
    if out.cc:
        msg["Cc"] = out.header(out.cc)
    msg["Subject"] = out.subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=account.email.rpartition("@")[2] or "metomail")
    if out.in_reply_to:
        msg["In-Reply-To"] = out.in_reply_to
    if out.references:
        msg["References"] = out.references
    msg["User-Agent"] = "metomail"
    body = out.body or ""
    # 7-bit on the wire: an 8-bit body needs BODY=8BITMIME, which smtplib
    # declares only for SMTPUTF8 messages, and not every server offers.
    msg.set_content(body, cte=None if body.isascii() else "quoted-printable")
    for filename, data, ctype in out.attachments:
        name = os.path.basename(filename.replace("\\", "/")) or "attachment"
        maintype, _, subtype = (ctype or "").partition("/")
        if not maintype or not subtype or "\n" in ctype:
            maintype, subtype = "application", "octet-stream"
        if (maintype, subtype) == ("message", "rfc822"):
            # RFC 2046 5.2.1: an attached email is never base64 or
            # quoted-printable. Sent as itself when it is 7-bit; otherwise as a
            # plain file, which every client still opens.
            if data.isascii() and max(map(len, data.splitlines()), default=0) <= 998:
                inner = message_from_bytes(data, policy=policy.default)
                msg.add_attachment(inner, filename=name, cte="7bit")
                continue
            maintype, subtype = "application", "octet-stream"
        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=name)
    return msg


def build_draft(account: Account, out: Outgoing) -> EmailMessage:
    """``out`` as a draft to store in the Drafts folder: what ``send`` would
    send, with its Bcc kept (only the sender's own copy carries it)."""
    out.validate(draft=True)
    try:
        msg = build(account, out)
        if out.bcc:
            msg["Bcc"] = out.header(out.bcc)
        msg.as_bytes()  # whatever cannot be written fails here, not in the queue
    except (ValueError, RecursionError) as exc:
        raise SendError("The draft could not be put together", "input") from exc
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


def _reply(exc: smtplib.SMTPResponseException) -> str:
    """The server's answer as text: ``451 4.3.0 Try again later``."""
    text = exc.smtp_error
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    return f"{exc.smtp_code} {' '.join(str(text).split())}".strip()


def _transmit(conn: smtplib.SMTP, sender: str, recipients: list[str], data: bytes) -> dict:
    sock = getattr(conn, "sock", None)
    if sock is not None:
        sock.settimeout(max(TRANSACTION_TIMEOUT, upload_timeout(len(data))))
    try:
        return conn.sendmail(sender, recipients, data)
    finally:
        # Back to the usual timeout for QUIT, so a server that sits on it does
        # not hold up the answer. smtplib drops the socket when it closes it.
        sock = getattr(conn, "sock", None)
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.settimeout(getattr(conn, "timeout", 30))


def send(account: Account, accounts: Accounts, out: Outgoing) -> tuple[EmailMessage, list[str]]:
    """Send ``out``; returns the message and the recipients the server
    refused while taking the rest (the message went to everyone else)."""
    out.validate()
    if account.smtp is None:
        raise SendError("This account has no SMTP server configured", "config")
    try:
        msg = build(account, out)
        # Flattened here, once: an attached email whose headers the generator
        # cannot write (hundreds of nested comments) is an input error, not a
        # 500 halfway through the SMTP session. And not by smtplib's
        # send_message, whose generator escapes every body line that starts
        # with "From " as ">From " (mbox quoting): recipients read
        # ">From Monday on", the Sent copy did not.
        data = msg.as_bytes(policy=msg.policy.clone(linesep="\r\n"))
    except (ValueError, RecursionError) as exc:
        raise SendError(
            "The message could not be put together; an attachment may be malformed", "input"
        ) from exc
    recipients = out.to + out.cc + out.bcc
    server = account.smtp
    try:
        credential = accounts.credential(account, "smtp")
    except OAuthError as exc:
        raise SendError(str(exc), "auth" if exc.kind == "auth" else "network") from exc
    connected = False
    try:
        with session(server, credential) as conn:
            connected = True
            refused = _transmit(conn, account.email, recipients, data)
    except smtplib.SMTPAuthenticationError as exc:
        raise SendError(_auth_message(credential), "auth") from exc
    except smtplib.SMTPNotSupportedError as exc:
        raise SendError(str(exc), "auth") from exc
    except smtplib.SMTPRecipientsRefused as exc:
        raise SendError(
            "The server refused the recipients: " + ", ".join(exc.recipients), "input"
        ) from exc
    except smtplib.SMTPSenderRefused as exc:
        raise SendError(
            f"{server.host} refused to send as {account.email}: {_reply(exc)}", "refused"
        ) from exc
    except smtplib.SMTPResponseException as exc:
        if not connected:  # a greeting or STARTTLS refused
            failed = f"Could not send through {server.host}: {_reply(exc)}"
            raise SendError(failed, "network") from exc
        raise SendError(f"{server.host} refused the message: {_reply(exc)}", "refused") from exc
    except ssl.SSLError as exc:
        raise SendError(f"TLS error talking to {server.host}: {exc.reason or exc}", "tls") from exc
    except (TimeoutError, smtplib.SMTPException, OSError) as exc:
        if connected:
            # The connection broke during the transaction, perhaps after the
            # server had taken the message: sending again could deliver it twice.
            raise SendError(
                f"The connection to {server.host} broke while sending, so the message may"
                " have been sent. Check with a recipient before sending it again.",
                "uncertain",
            ) from exc
        raise SendError(f"Could not send through {server.host}: {exc}", "network") from exc
    if refused:
        log.warning(
            "%s: the server refused %d of %d recipients", account.id, len(refused), len(recipients)
        )
    return msg, sorted(refused or {})
