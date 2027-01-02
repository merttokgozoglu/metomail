#!/usr/bin/env python3
"""Fill the test IMAP server with the browser suite's mailboxes.

Three mailboxes, each emptied first so every run starts from the same state:

  corpus  every file in corpus/*.eml, in the Inbox (real-world HTML shapes;
          see README.md for what each one is there to break)
  flows   a handful of plain messages the main-flow tests act on
  bulk    200 messages, for the thread list

Standard library only. Prints a JSON summary: user name and Inbox count for
each mailbox, which the suite checks after the first sync.

    tests/e2e/fixtures/seed.py --host 127.0.0.1 --port 11143
"""

from __future__ import annotations

import argparse
import email.message
import email.utils
import imaplib
import io
import json
import sys
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
FOLDERS = ["INBOX", "Sent", "Drafts", "Trash", "Junk", "Archive", "Cloud Providers"]
DOMAIN = "metomail.test"
# Fixed dates: the list order, and so every screenshot, is the same each run.
BASE = 1_796_000_000  # 2026-11-30


def quote(folder: str) -> str:
    return '"' + folder.replace("\\", "\\\\").replace('"', '\\"') + '"'


def crlf(data: bytes) -> bytes:
    return data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")


def empty(conn: imaplib.IMAP4) -> None:
    for folder in FOLDERS:
        typ, _ = conn.select(quote(folder))
        if typ != "OK":
            continue
        typ, data = conn.search(None, "ALL")
        if typ == "OK" and data and data[0]:
            conn.store("1:*", "+FLAGS.SILENT", "(\\Deleted)")
            conn.expunge()
        conn.close()


def append(conn: imaplib.IMAP4, folder: str, raw: bytes, flags: str = "") -> None:
    typ, data = conn.append(quote(folder), f"({flags})" if flags else None, None, crlf(raw))
    if typ != "OK":
        raise RuntimeError(f"APPEND to {folder} failed: {data!r}")


def plain(sender: str, to: str, subject: str, body: str, msgid: str, when: int) -> bytes:
    head = (
        f"From: {sender}\n"
        f"To: {to}\n"
        f"Subject: {subject}\n"
        f"Date: {email.utils.formatdate(when)}\n"
        f"Message-ID: <{msgid}@e2e.{DOMAIN}>\n"
        "MIME-Version: 1.0\n"
        "Content-Type: text/plain; charset=utf-8\n"
        "Content-Transfer-Encoding: 8bit\n\n"
    )
    return (head + body).encode("utf-8")


FLOWS = [
    ("open", "Flow: open me", "The quick brown fox opens this conversation."),
    ("archive", "Flow: archive me", "Archive this one, then undo it."),
    ("trash", "Flow: trash me", "This one goes to the Trash."),
    ("star", "Flow: star me", "Star this one."),
    ("read", "Flow: read me", "Read me, then mark me unread again."),
    ("needle", "Flow: search target", "The word zebraquokka appears only in this message."),
    ("filler1", "Flow: filler one", "Nothing to see."),
    ("filler2", "Flow: filler two", "Nothing to see either."),
]


def with_document(user: str) -> bytes:
    """A message whose attached Word file has a word that it has not."""
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w") as out:
        text = "<w:p><w:r><w:t>The word narwhalfig is only in here.</w:t></w:r></w:p>"
        ns = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
        out.writestr("word/document.xml", f"<w:document {ns}><w:body>{text}</w:body></w:document>")
    mail = email.message.EmailMessage()
    mail["From"] = "Flow Sender <flows@example.org>"
    mail["To"] = user
    mail["Subject"] = "Flow: with a document"
    mail["Date"] = email.utils.formatdate(BASE - len(FLOWS) * 3600)
    mail["Message-ID"] = f"<flow-document@e2e.{DOMAIN}>"
    mail.set_content("See the file.")
    mail.add_attachment(
        packed.getvalue(),
        maintype="application",
        subtype="vnd.openxmlformats-officedocument.wordprocessingml.document",
        filename="Quarterly plan with a name that goes on and on.docx",
    )
    return mail.as_bytes()


def seed_corpus(conn: imaplib.IMAP4, user: str) -> int:
    files = sorted((HERE / "corpus").glob("*.eml"))
    for path in files:
        append(conn, "INBOX", path.read_bytes())
    return len(files)


def seed_flows(conn: imaplib.IMAP4, user: str) -> int:
    for i, (key, subject, body) in enumerate(FLOWS):
        raw = plain(
            "Flow Sender <flows@example.org>",
            user,
            subject,
            body + "\n",
            f"flow-{key}",
            BASE - i * 3600,
        )
        append(conn, "INBOX", raw)
    append(conn, "INBOX", with_document(user))
    return len(FLOWS) + 1


def seed_bulk(conn: imaplib.IMAP4, user: str) -> int:
    names = ["Ada Lovelace", "Grace Hopper", "Alan Turing", "Katherine Johnson", "Linus Torvalds"]
    for i in range(1, 201):
        sender = f"{names[i % len(names)]} <sender{i % 17}@bulk.example>"
        subject = f"Bulk message {i:03d}"
        if i % 25 == 0:
            # Long subjects and sender names: rows must truncate, not widen the list.
            subject += " " + "with a subject line that goes on and on " * 6
            sender = f"{'Someone With A Remarkably Long Display Name ' * 3}<long{i}@bulk.example>"
        if i % 40 == 0:
            subject += " " + "x" * 300  # one unbroken word
        body = f"Body of bulk message {i:03d}.\n\nE2E-END bulk-{i:03d}\n"
        flags = "\\Seen" if i % 3 else ""
        if i % 11 == 0:
            flags = (flags + " \\Flagged").strip()
        append(
            conn,
            "INBOX",
            plain(sender, user, subject, body, f"bulk-{i:03d}", BASE - i * 1800),
            flags,
        )
    return 200


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=11143)
    ap.add_argument("--password", default="devpassword")
    ap.add_argument("--prefix", default="e-", help="user names start with this")
    args = ap.parse_args()

    out = {}
    for name, fill in (("corpus", seed_corpus), ("flows", seed_flows), ("bulk", seed_bulk)):
        user = f"{args.prefix}{name}@{DOMAIN}"
        try:
            conn = imaplib.IMAP4(args.host, args.port)
            conn.login(user, args.password)
        except (OSError, imaplib.IMAP4.error) as exc:
            print(f"cannot log in to {args.host}:{args.port} as {user}: {exc}", file=sys.stderr)
            return 1
        try:
            empty(conn)
            count = fill(conn, user)
        finally:
            conn.logout()
        out[name] = {"user": user, "inbox": count}
    json.dump(out, sys.stdout)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
