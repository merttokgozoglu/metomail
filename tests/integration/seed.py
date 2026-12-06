"""A synthetic mailbox with the shapes that have broken mail clients before.

* a folder whose name contains a space ("Cloud Providers")
* Message-IDs containing a double quote
* bodies that are not valid UTF-8
* a message larger than 1 MB
* unread, flagged and answered messages
"""

from __future__ import annotations

import email.utils
import imaplib
import time

FOLDERS = {
    "INBOX": 12,
    "Sent": 4,
    "Drafts": 2,
    "Trash": 2,
    "Junk": 2,
    "Archive": 5,
    "Cloud Providers": 3,
}


def message(
    i: int,
    folder: str,
    user: str,
    *,
    weird_id: bool = False,
    latin: bool = False,
    big: bool = False,
    subject: str | None = None,
) -> bytes:
    msgid = f'seed{i}."quoted"@test.invalid' if weird_id else f"seed{i}@test.invalid"
    body = f"Synthetic message {i} in {folder}.\n".encode()
    if latin:
        body += "Türkçe: ödeme yapıldı\n".encode("cp1254")
    if big:
        body += b"X" * 1_200_000
    head = (
        f"From: Sender {i} <sender{i}@test.invalid>\r\n"
        f"To: {user}\r\n"
        f"Subject: {subject or f'{folder} message {i}'}\r\n"
        f"Message-ID: <{msgid}>\r\n"
        f"Date: {email.utils.formatdate(time.time() - i * 3600, localtime=True)}\r\n"
        f"MIME-Version: 1.0\r\n"
        f"Content-Type: text/plain; charset={'iso-8859-9' if latin else 'utf-8'}\r\n\r\n"
    ).encode("ascii")
    return head + body.replace(b"\n", b"\r\n")


def connect(host: str, port: int, user: str, password: str) -> imaplib.IMAP4:
    conn = imaplib.IMAP4(host, port)
    conn.login(user, password)
    return conn


def seed(host: str, port: int, user: str, password: str) -> dict[str, int]:
    conn = connect(host, port, user, password)
    n = 0
    for folder, count in FOLDERS.items():
        target = f'"{folder}"'
        for _ in range(count):
            n += 1
            flags = []
            if n % 3 == 0:
                flags.append("\\Seen")
            if n % 5 == 0:
                flags.append("\\Flagged")
            typ, data = conn.append(
                target,
                "(" + " ".join(flags) + ")" if flags else None,
                None,
                message(n, folder, user, weird_id=n % 7 == 0, latin=n % 4 == 0, big=n == 9),
            )
            if typ != "OK":
                raise RuntimeError(f"APPEND to {folder} failed: {data}")
    conn.logout()
    return dict(FOLDERS)


def folder_count(conn: imaplib.IMAP4, folder: str) -> int:
    typ, data = conn.select(f'"{folder}"', readonly=True)
    if typ != "OK":
        return -1
    return int(data[0])


def search(conn: imaplib.IMAP4, folder: str, criteria: str) -> list[bytes]:
    conn.select(f'"{folder}"', readonly=True)
    typ, data = conn.search(None, criteria)
    return data[0].split() if typ == "OK" and data and data[0] else []


def rich_message(user: str) -> bytes:
    """A message with an inline picture, a PDF attachment and an invitation."""
    from email.message import EmailMessage

    msg = EmailMessage()
    msg["From"] = "Planner <planner@test.invalid>"
    msg["To"] = user
    msg["Subject"] = "Quarterly planning"
    msg["Message-ID"] = "<rich-1@test.invalid>"
    msg["Date"] = email.utils.formatdate(localtime=True)
    msg.set_content("Agenda attached. See you there.")
    msg.add_alternative(
        '<p>Agenda attached.</p><img src="cid:chart@test.invalid">'
        '<img src="https://tracker.invalid/pixel.gif">',
        subtype="html",
    )
    msg.get_payload()[1].add_related(
        b"\x89PNG\r\n\x1a\nfake", maintype="image", subtype="png", cid="<chart@test.invalid>"
    )
    msg.add_attachment(
        b"%PDF-1.4 fake", maintype="application", subtype="pdf", filename="agenda.pdf"
    )
    msg.add_attachment(
        "BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nSUMMARY:Planning\r\nDTSTART:20260310T090000Z\r\n"
        "DTEND:20260310T100000Z\r\nLOCATION:Room 4\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n",
        subtype="calendar",
        filename="invite.ics",
    )
    return msg.as_bytes()
