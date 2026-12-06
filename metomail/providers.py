"""Server settings for well-known providers, and guesses for everyone else.

Adding an account starts from the email address alone. A known domain gets
its provider's published settings; an unknown one gets the usual host names
to try. Either way the user can edit everything before connecting, and the
connection test is what decides.
"""

from __future__ import annotations

from dataclasses import dataclass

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
