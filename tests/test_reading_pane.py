"""Opening real-world mail in the reading pane (swarm round, 2026-12-18).

Each test failed before its fix.
"""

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

needs_notmuch = pytest.mark.skipif(not shutil.which("notmuch"), reason="needs notmuch")


def _service(tmp_path: Path) -> AccountService:
    settings = Settings(data_dir=tmp_path / "data")
    settings.ensure_dirs()
    store = Store(settings.db_path)
    accounts = Accounts(store, settings)
    acct = accounts.save(
        Account(
            id="a",
            email="me@example.com",
            imap=Server("imap.example.com", 993, "ssl", "me"),
            roles={"inbox": "INBOX"},
        ),
        imap_password="pw",
    )
    write_notmuch_config(acct, accounts)
    return AccountService(acct, accounts, store)


def _deliver(svc: AccountService, *raws: bytes) -> None:
    d = svc.nm.mail_dir / "INBOX"
    for sub in ("cur", "new", "tmp"):
        (d / sub).mkdir(parents=True, exist_ok=True)
    for raw in raws:
        (d / "cur" / f"{time.time_ns()}.{uuid.uuid4().hex}.host:2,").write_bytes(raw)
    svc.nm.new()
    reconcile(svc.nm, svc.account, full=True)


LATIN1_ATTACHMENT = (
    b"From: office@corp.test\r\nTo: me@example.com\r\nSubject: export\r\n"
    b"Message-ID: <latin1@corp.test>\r\nMIME-Version: 1.0\r\n"
    b'Content-Type: multipart/mixed; boundary="B"\r\n\r\n'
    b"--B\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nThe export is attached.\r\n"
    # A text part with no charset: notmuch copies its bytes into the JSON.
    b"--B\r\nContent-Type: text/csv\r\nContent-Disposition: attachment; filename=data.csv\r\n"
    b"\r\nna\xefve;caf\xe9\r\n--B--\r\n"
)

LATIN1_BODY = (
    b"From: old@mailer.test\r\nTo: me@example.com\r\nSubject: hello\r\n"
    b"Message-ID: <latin1-body@mailer.test>\r\n\r\nGr\xfc\xdfe aus K\xf6ln\r\n"
)


@needs_notmuch
def test_a_text_part_without_a_charset_does_not_make_the_thread_unreadable(
    tmp_path: Path,
) -> None:
    svc = _service(tmp_path)
    _deliver(svc, LATIN1_ATTACHMENT, LATIN1_BODY)
    [row] = svc.nm.search_threads("id:latin1@corp.test")
    thread = svc.get_thread(row["thread"])
    assert thread is not None
    assert "The export is attached." in thread["messages"][0]["body_text"]
    [row2] = svc.nm.search_threads("id:latin1-body@mailer.test")
    plain = svc.get_thread(row2["thread"])
    assert plain is not None and "aus K" in plain["messages"][0]["body_text"]
    # The thread list's snippets for the page held both and failed with them.
    assert set(svc.snippets([row["thread"], row2["thread"]])) == {row["thread"], row2["thread"]}


def _forward(outer_text: str, inner: bytes, mid: str) -> bytes:
    return (
        (
            f"From: boss@corp.test\r\nTo: me@example.com\r\nSubject: fwd\r\nMessage-ID: <{mid}>\r\n"
            'MIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary="O"\r\n\r\n'
            f"--O\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n{outer_text}\r\n"
            "--O\r\nContent-Type: message/rfc822\r\nContent-Disposition: inline\r\n\r\n"
        ).encode()
        + inner
        + b"\r\n--O--\r\n"
    )


INNER_TEXT = (
    b"From: Travel <trips@travel.test>\r\nSubject: Trip <details>\r\n"
    b"Date: Thu, 17 Dec 2026 10:55:53 +0300\r\n\r\nFlight TK1234 departs 10:40.\r\n"
)
INNER_HTML = (
    b"From: Reports <reports@corp.test>\r\nSubject: Weekly report\r\nMIME-Version: 1.0\r\n"
    b'Content-Type: multipart/alternative; boundary="I"\r\n\r\n'
    b"--I\r\nContent-Type: text/plain\r\n\r\nreport as text\r\n"
    b"--I\r\nContent-Type: text/html\r\n\r\n<h2>Weekly report</h2>\r\n--I--\r\n"
)


@needs_notmuch
def test_an_email_forwarded_inline_is_shown(tmp_path: Path) -> None:
    svc = _service(tmp_path)
    _deliver(svc, _forward("See below.", INNER_TEXT, "fwd-text@corp.test"))
    message = svc.get_message("fwd-text@corp.test")
    assert message is not None
    [m] = message["messages"]
    assert m["body_html"] == ""
    assert "See below." in m["body_text"]
    assert "Forwarded message" in m["body_text"]
    assert "Subject: Trip <details>" in m["body_text"]
    assert "Flight TK1234 departs 10:40." in m["body_text"]


@needs_notmuch
def test_a_text_note_is_shown_beside_a_forwarded_html_email(tmp_path: Path) -> None:
    svc = _service(tmp_path)
    _deliver(svc, _forward("Please <read> this.", INNER_HTML, "fwd-html@corp.test"))
    message = svc.get_message("fwd-html@corp.test")
    assert message is not None
    [m] = message["messages"]
    shown = m["body_html"]
    note, header, report = (
        shown.find("Please &lt;read&gt; this."),
        shown.find("Forwarded message"),
        shown.find("<h2>Weekly report</h2>"),
    )
    assert -1 < note < header < report
    # The text alternative of the forwarded email is not shown twice...
    assert "report as text" not in shown
    # ...but replies still quote it.
    assert "report as text" in m["body_text"]


@needs_notmuch
def test_alternatives_still_show_only_the_html(tmp_path: Path) -> None:
    svc = _service(tmp_path)
    raw = (
        b"From: a@corp.test\r\nTo: me@example.com\r\nSubject: alt\r\nMessage-ID: <alt@corp.test>\r\n"
        + INNER_HTML.split(b"\r\n", 2)[2]
    )
    _deliver(svc, raw)
    message = svc.get_message("alt@corp.test")
    assert message is not None
    assert message["messages"][0]["body_html"] == "<h2>Weekly report</h2>"


ATTACHED = (
    b"From: office@corp.test\r\nTo: me@example.com\r\nSubject: report\r\n"
    b"Message-ID: <renamed@corp.test>\r\nMIME-Version: 1.0\r\n"
    b'Content-Type: multipart/mixed; boundary="B"\r\n\r\n'
    b"--B\r\nContent-Type: text/plain\r\n\r\nReport attached.\r\n"
    b"--B\r\nContent-Type: application/pdf\r\nContent-Disposition: attachment; filename=q4.pdf\r\n"
    b"Content-Transfer-Encoding: base64\r\n\r\nJVBERi0xLjQK\r\n--B--\r\n"
)


@needs_notmuch
def test_attachments_are_listed_while_the_file_is_being_renamed(tmp_path: Path) -> None:
    # Opening an unread message marks it read, which renames its file
    # (…:2, → …:2,S); mbsync does the same for flags changed elsewhere. A
    # read before the index catches up found no file and listed nothing.
    svc = _service(tmp_path)
    _deliver(svc, ATTACHED)
    [indexed] = svc.nm.text("search", "--output=files", "--", "id:renamed@corp.test").split()
    old = Path(indexed)
    old.rename(old.with_name(old.name.split(":2,")[0] + ":2,S"))
    assert [a["filename"] for a in svc.attachments("renamed@corp.test")] == ["q4.pdf"]
    assert svc.attachment("renamed@corp.test", 2) == (b"%PDF-1.4\n", "q4.pdf")
    assert b"Report attached." in svc.raw_bytes("renamed@corp.test")
