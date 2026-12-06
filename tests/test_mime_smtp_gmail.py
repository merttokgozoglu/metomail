from __future__ import annotations

from email.message import EmailMessage
from pathlib import Path

import pytest

from metomail import mime, smtp
from metomail.accounts import Account, Accounts, Server
from metomail.gmail import label_to_tag, parse_labels
from metomail.settings import Settings
from metomail.store import Store


def _raw_with_parts() -> EmailMessage:
    msg = EmailMessage()
    msg["Subject"] = "pics"
    msg.set_content("text")
    msg.add_alternative('<p>hi <img src="cid:logo@x"> <img src="cid:evil@x"></p>', subtype="html")
    html = msg.get_payload()[1]
    html.add_related(b"\x89PNG fake", maintype="image", subtype="png", cid="<logo@x>")
    html.add_related(b"alert(1)", maintype="text", subtype="javascript", cid="<evil@x>")
    msg.add_attachment(b"%PDF", maintype="application", subtype="pdf", filename="report.pdf")
    return msg


def test_sender_media_types_are_never_echoed() -> None:
    assert mime.safe_media_type("image/png") == "image/png"
    for hostile in ('image/png" onerror="x', "text/html", "image/svg+xml", "text/javascript"):
        assert mime.safe_media_type(hostile) == "application/octet-stream"


def test_cid_images_become_data_uris_and_scripts_do_not() -> None:
    raw = _raw_with_parts()
    out = mime.inline_cid_images(
        '<img src="cid:logo@x"><img src="cid:evil@x"><img src="cid:gone">',
        raw,
        lambda cid: f"/inline?cid={cid}",
    )
    assert 'src="data:image/png;base64,' in out
    assert "data:text/javascript" not in out
    assert "data:application/octet-stream;base64," in out
    assert 'src="/inline?cid=gone"' in out


def test_attachment_listing_and_parts() -> None:
    raw = _raw_with_parts()
    items = mime.list_attachments(raw)
    names = [a["filename"] for a in items]
    assert "report.pdf" in names
    pdf = next(a for a in items if a["filename"] == "report.pdf")
    part = mime.get_part(raw, pdf["index"])
    assert part is not None and mime.part_bytes(part) == b"%PDF"
    assert mime.get_part(raw, 0) is None  # the multipart container itself


def test_charset_meta_is_stripped() -> None:
    html = '<meta charset="iso-8859-1"><meta http-equiv="Content-Type" content="text/html; charset=x">ok'
    assert mime.strip_charset_meta(html) == "ok"


def test_calendar_parsing() -> None:
    ics = (
        "BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nSUMMARY:Planning\\, Q3\r\n"
        "DTSTART;TZID=Europe/Amsterdam:20260301T100000\r\nDTEND:20260301T110000Z\r\n"
        'LOCATION:Room 1\r\nORGANIZER;CN="Ada":mailto:ada@example.com\r\n'
        "DESCRIPTION:Line one\\nline\r\n  two\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    )
    [event] = mime.parse_ics_events(ics)
    assert event["summary"] == "Planning, Q3"
    assert event["start"].startswith("2026-03-01T10:00:00+01:00")
    assert event["end"] == "2026-03-01T11:00:00+00:00"
    assert event["organizer"] == "Ada"
    assert event["description"] == "Line one\nline two"
    assert mime.parse_ics_datetime("20260301") == "2026-03-01"


def test_gmail_label_parsing() -> None:
    line = (
        b'1 (X-GM-LABELS ("\\\\Inbox" "\\\\Important" Work "Cloud Providers" '
        b'"[Gmail]/Starred" "G&APY-rev") UID 5)'
    )
    labels = parse_labels(line)
    assert "Work" in labels and "Cloud Providers" in labels and "Görev" in labels
    tags = {t for t in map(label_to_tag, labels) if t}
    assert tags == {"Work", "Cloud Providers", "Görev"}
    assert parse_labels(b"1 (UID 5)") is None  # no label item: unknown, not empty
    assert parse_labels(b"1 (UID 5 X-GM-LABELS ())") == []


# --- sending -----------------------------------------------------------------------


@pytest.fixture
def account(tmp_path: Path) -> tuple[Account, Accounts]:
    settings = Settings(data_dir=tmp_path / "data")
    settings.ensure_dirs()
    accounts = Accounts(Store(settings.db_path), settings)
    acct = accounts.save(
        Account(
            id="ada",
            email="ada@example.com",
            name="Ada Lovelace",
            imap=Server("imap.example.com", 993, "ssl", "ada"),
            smtp=Server("smtp.example.com", 465, "ssl", "ada"),
            roles={"inbox": "INBOX", "sent": "Sent"},
        ),
        imap_password="pw",
    )
    return acct, accounts


@pytest.mark.parametrize(
    "out",
    [
        smtp.Outgoing(to=[]),
        smtp.Outgoing(to=["not an address"]),
        smtp.Outgoing(to=["a@b.co"], subject="two\nlines"),
        smtp.Outgoing(to=["a@b.co"], in_reply_to="no-brackets@x"),
        smtp.Outgoing(to=["a@b.co"], references="<ok@x> bad"),
        smtp.Outgoing(
            to=["a@b.co"], attachments=[("big", b"x" * (smtp.MAX_ATTACHMENTS + 1), "a/b")]
        ),
    ],
)
def test_outgoing_validation(out: smtp.Outgoing) -> None:
    with pytest.raises(smtp.SendError):
        out.validate()


def test_build_message(account: tuple[Account, Accounts]) -> None:
    acct, _ = account
    msg = smtp.build(
        acct,
        smtp.Outgoing(
            to=["bob@example.org"],
            cc=["carol@example.org"],
            subject="Hi ünïcode",
            body="Hello",
            in_reply_to="<orig@example.org>",
            references="<orig@example.org>",
            attachments=[("../../etc/passwd", b"data", "text/plain\nInjected: yes")],
        ),
    )
    assert msg["From"] == "Ada Lovelace <ada@example.com>"
    assert msg["In-Reply-To"] == "<orig@example.org>"
    assert msg["Message-ID"].endswith("@example.com>")
    att = next(msg.iter_attachments())
    assert att.get_filename() == "passwd"
    assert att.get_content_type() == "application/octet-stream"
    assert "Injected" not in msg.as_string()


def test_send_uses_tls(monkeypatch: pytest.MonkeyPatch, account: tuple[Account, Accounts]) -> None:
    acct, accounts = account
    sent: dict = {}

    class FakeSMTP:
        def __init__(self, host, port, timeout, context):
            sent["host"], sent["context"] = host, context

        def login(self, user, password):
            sent["login"] = (user, password)

        def send_message(self, msg, from_addr, to_addrs):
            sent["to"] = to_addrs

        def quit(self):
            pass

    monkeypatch.setattr(smtp.smtplib, "SMTP_SSL", FakeSMTP)
    smtp.send(acct, accounts, smtp.Outgoing(to=["b@x.org"], bcc=["hidden@x.org"], body="hi"))
    assert sent["login"] == ("ada", "pw")
    assert sent["to"] == ["b@x.org", "hidden@x.org"]
    assert sent["context"].verify_mode.name == "CERT_REQUIRED"
    # Nothing is written into the local Maildir: Sent copies go to the server.
    assert not (accounts.mail_dir("ada") / "Sent").exists()


def test_address_parsing() -> None:
    assert smtp.parse_addresses(['"Doe, Jane" <jane@x.org>, bob@y.org']) == [
        "jane@x.org",
        "bob@y.org",
    ]


def test_display_names_cannot_impersonate_an_address() -> None:
    from metomail.service import _addresses

    [parsed] = _addresses('"<boss@trusted.example>" <attacker@evil.example>')
    assert parsed == {"name": "<boss@trusted.example>", "email": "attacker@evil.example"}
    assert _addresses('"Doe, Jane" <JANE@x.org>, bob@y.org') == [
        {"name": "Doe, Jane", "email": "jane@x.org"},
        {"name": "", "email": "bob@y.org"},
    ]
    assert _addresses("undisclosed-recipients:;") == []


def test_text_attachments_keep_their_bytes() -> None:
    msg = EmailMessage()
    msg.set_content("see attached")
    msg.add_attachment(
        "café;naïve\n".encode("latin-1"),
        maintype="text",
        subtype="csv",
        filename="data.csv",
        params={"charset": "latin-1"},
    )
    raw = mime.parse_raw(msg.as_bytes())
    [att] = [a for a in mime.list_attachments(raw) if a["filename"] == "data.csv"]
    part = mime.get_part(raw, att["index"])
    assert part is not None
    assert mime.part_bytes(part) == "café;naïve\n".encode("latin-1")


def test_calendar_unfolding_is_linear() -> None:
    import time

    ics = "BEGIN:VEVENT\r\nDESCRIPTION:x\r\n" + " y\r\n" * 200_000 + "SUMMARY:s\r\nEND:VEVENT\r\n"
    started = time.perf_counter()
    [event] = mime.parse_ics_events(ics)
    assert time.perf_counter() - started < 2
    assert len(event["description"]) == 200_001


def test_gmail_labels_named_like_system_tags_stay_labels() -> None:
    assert label_to_tag("Spam") == "Spam (label)"
    assert label_to_tag("archive") == "archive (label)"
    assert label_to_tag("Projects") == "Projects"
