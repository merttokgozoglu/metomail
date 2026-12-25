"""Server settings for well-known providers, and guesses for everyone else.

Adding an account starts from the email address alone. A known domain gets
its provider's published settings; an unknown one gets the usual host names
to try. Either way the user can edit everything before connecting, and the
connection test is what decides.
"""

from __future__ import annotations

import imaplib
import smtplib
import socket
import ssl
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Literal

from metomail.accounts import Security, Server


@dataclass(frozen=True)
class Preset:
    id: str
    name: str
    domains: tuple[str, ...]
    imap: tuple[str, int, Security]
    smtp: tuple[str, int, Security]
    note: str = ""
    supported: bool = True


APP_PW_HINT = "Use an app password, not your normal password."

PRESETS: tuple[Preset, ...] = (
    Preset(
        "gmail",
        "Gmail",
        ("gmail.com", "googlemail.com"),
        ("imap.gmail.com", 993, "ssl"),
        ("smtp.gmail.com", 465, "ssl"),
        "Use an app password (Google Account → Security → App passwords). "
        "IMAP must be enabled in Gmail settings.",
    ),
    Preset(
        "fastmail",
        "Fastmail",
        ("fastmail.com", "fastmail.fm", "messagingengine.com"),
        ("imap.fastmail.com", 993, "ssl"),
        ("smtp.fastmail.com", 465, "ssl"),
        APP_PW_HINT,
    ),
    Preset(
        "icloud",
        "iCloud Mail",
        ("icloud.com", "me.com", "mac.com"),
        ("imap.mail.me.com", 993, "ssl"),
        ("smtp.mail.me.com", 587, "starttls"),
        "Use an app-specific password from your Apple Account.",
    ),
    Preset(
        "yahoo",
        "Yahoo Mail",
        ("yahoo.com", "ymail.com", "rocketmail.com"),
        ("imap.mail.yahoo.com", 993, "ssl"),
        ("smtp.mail.yahoo.com", 465, "ssl"),
        APP_PW_HINT,
    ),
    Preset(
        "aol",
        "AOL Mail",
        ("aol.com",),
        ("imap.aol.com", 993, "ssl"),
        ("smtp.aol.com", 465, "ssl"),
        APP_PW_HINT,
    ),
    Preset(
        "mailbox-org",
        "mailbox.org",
        ("mailbox.org",),
        ("imap.mailbox.org", 993, "ssl"),
        ("smtp.mailbox.org", 465, "ssl"),
    ),
    Preset(
        "posteo",
        "Posteo",
        ("posteo.de", "posteo.net"),
        ("posteo.de", 993, "ssl"),
        ("posteo.de", 465, "ssl"),
    ),
    Preset(
        "gmx",
        "GMX",
        ("gmx.com", "gmx.net", "gmx.de", "gmx.at", "gmx.ch"),
        ("imap.gmx.net", 993, "ssl"),
        ("mail.gmx.net", 587, "starttls"),
        "IMAP access must be enabled in the GMX web settings.",
    ),
    Preset(
        "web-de",
        "WEB.DE",
        ("web.de",),
        ("imap.web.de", 993, "ssl"),
        ("smtp.web.de", 587, "starttls"),
        "IMAP access must be enabled in the WEB.DE web settings.",
    ),
    Preset(
        "zoho",
        "Zoho Mail",
        ("zoho.com", "zohomail.com"),
        ("imap.zoho.com", 993, "ssl"),
        ("smtp.zoho.com", 465, "ssl"),
        APP_PW_HINT,
    ),
    Preset(
        "yandex",
        "Yandex Mail",
        ("yandex.com", "yandex.ru", "ya.ru"),
        ("imap.yandex.com", 993, "ssl"),
        ("smtp.yandex.com", 465, "ssl"),
        APP_PW_HINT,
    ),
    Preset(
        "mail-ru",
        "Mail.ru",
        ("mail.ru", "inbox.ru", "list.ru", "bk.ru"),
        ("imap.mail.ru", 993, "ssl"),
        ("smtp.mail.ru", 465, "ssl"),
        APP_PW_HINT,
    ),
    Preset(
        "outlook",
        "Outlook.com / Microsoft 365",
        ("outlook.com", "hotmail.com", "live.com", "msn.com"),
        ("outlook.office365.com", 993, "ssl"),
        ("smtp.office365.com", 587, "starttls"),
        "Microsoft accounts require OAuth sign-in, which metomail does not support yet.",
        supported=False,
    ),
    Preset(
        "tuta",
        "Tuta",
        ("tuta.com", "tutanota.com", "tutanota.de", "tutamail.com", "tuta.io", "keemail.me"),
        ("", 993, "ssl"),
        ("", 465, "ssl"),
        "Tuta offers no IMAP. Keep a local archive instead, and import the mail export of "
        "Tuta's desktop app into it.",
        supported=False,
    ),
)


def preset_for(email: str) -> Preset | None:
    domain = email.rpartition("@")[2].lower().strip()
    for preset in PRESETS:
        if domain in preset.domains:
            return preset
    return None


def suggest(email: str) -> dict[str, object]:
    """Server settings to pre-fill for an address."""
    email = email.strip()
    domain = email.rpartition("@")[2].lower()
    preset = preset_for(email)
    if preset:
        imap_host, imap_port, imap_sec = preset.imap
        smtp_host, smtp_port, smtp_sec = preset.smtp
        return {
            "provider": preset.id,
            "provider_name": preset.name,
            "note": preset.note,
            "supported": preset.supported,
            "imap": Server(imap_host, imap_port, imap_sec, email).__dict__,
            "smtp": Server(smtp_host, smtp_port, smtp_sec, email).__dict__,
            "known": True,
        }
    return {
        "provider": "generic",
        "provider_name": domain,
        "note": "",
        "supported": True,
        "imap": Server(f"imap.{domain}", 993, "ssl", email).__dict__,
        "smtp": Server(f"smtp.{domain}", 465, "ssl", email).__dict__,
        "known": False,
    }


def candidates(email: str) -> list[Server]:
    """IMAP servers worth trying for an unknown domain, most likely first."""
    domain = email.rpartition("@")[2].lower()
    out: list[Server] = []
    for host in (f"imap.{domain}", f"mail.{domain}", domain):
        out.append(Server(host, 993, "ssl", email))
        out.append(Server(host, 143, "starttls", email))
    return out


# --- why a connection test failed ---------------------------------------------

# Where each protocol speaks TLS from the first byte, and where it starts in
# plain text and upgrades with STARTTLS.
_PORTS = {"imap": {"ssl": 993, "starttls": 143}, "smtp": {"ssl": 465, "starttls": 587}}
_LABEL = {"imap": "The incoming (IMAP) server", "smtp": "The outgoing (SMTP) server"}
# OpenSSL's reasons when the other end does not answer with TLS at all.
_NOT_TLS = {
    "WRONG_VERSION_NUMBER",
    "RECORD_LAYER_FAILURE",
    "PACKET_LENGTH_TOO_LONG",
    "HTTP_REQUEST",
    "UNKNOWN_PROTOCOL",
}


def _causes(exc: BaseException) -> Iterator[BaseException]:
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def explain(
    server: Server, protocol: Literal["imap", "smtp"], exc: BaseException
) -> tuple[str, str] | None:
    """A message and kind for a failed connection test that names the server
    and says what to change, or None to keep the original message.

    The low-level texts ("TLS handshake failed: WRONG_VERSION_NUMBER",
    "[Errno -2] Name or service not known", a 20-second "timed out" for a
    plain connection to a TLS port) left people guessing which setting was
    wrong.
    """
    where = f"{_LABEL[protocol]} {server.host}:{server.port}"
    ssl_port, starttls_port = _PORTS[protocol]["ssl"], _PORTS[protocol]["starttls"]
    causes = list(_causes(exc))[1:]
    timed_out = any(
        isinstance(c, TimeoutError)
        or (isinstance(c, smtplib.SMTPServerDisconnected) and "timed out" in str(c))
        for c in causes
    )
    for cause in causes:
        if isinstance(cause, ssl.SSLCertVerificationError):
            return (
                f"{where} has a certificate this machine does not trust "
                f"({cause.verify_message}). metomail only connects to servers with a "
                "valid certificate.",
                "tls",
            )
        if (
            isinstance(cause, ssl.SSLError)
            and server.security == "ssl"
            and (cause.reason in _NOT_TLS or "wrong version number" in str(cause))
        ):
            return (
                f"{where} does not speak SSL/TLS on port {server.port}. "
                f"Choose STARTTLS (usually port {starttls_port}), or SSL/TLS with "
                f"port {ssl_port}.",
                "tls",
            )
        if (
            isinstance(cause, (imaplib.IMAP4.error, smtplib.SMTPNotSupportedError))
            and "not supported by server" in str(cause)
            and server.security == "starttls"
        ):
            return (
                f"{where} does not offer STARTTLS on port {server.port}. "
                f"Choose SSL/TLS (usually port {ssl_port}), or check the port.",
                "tls",
            )
        if isinstance(cause, socket.gaierror):
            return (
                f"{_LABEL[protocol]} {server.host} was not found: check the server name.",
                "network",
            )
        if isinstance(cause, ConnectionRefusedError):
            return (
                f"{where} refused the connection: nothing answers on port "
                f"{server.port}. Check the port.",
                "network",
            )
        if isinstance(cause, smtplib.SMTPResponseException) and cause.smtp_code == -1:
            return (
                f"{where} did not answer like a mail server: check the port.",
                "protocol",
            )
    if timed_out:
        if server.security != "ssl" and server.port == ssl_port:
            return (
                f"{where} did not answer. Port {ssl_port} expects SSL/TLS from the start: "
                "choose SSL/TLS.",
                "tls",
            )
        return (
            f"{where} did not answer in time. Check the server name and port, and that "
            "this machine can reach it (a firewall may drop the connection).",
            "network",
        )
    return None
