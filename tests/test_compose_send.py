"""What leaves when you press Send (compose-and-send audit, December 2026).

Attachments were never sent (the upload check named FastAPI's UploadFile,
request.form() returns Starlette's); one odd display name made a whole Cc or
Bcc list vanish; recipients the server refused were reported as sent; an
attached email went out base64-encoded and a received one could not be
listed or forwarded; some inputs ended in a 500.
"""

from __future__ import annotations

import contextlib
import json
import resource
import shutil
import smtplib
import socketserver
import threading
import time
from email import message_from_bytes, policy
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import pytest
from fastapi.testclient import TestClient

from metomail import mime, smtp
from metomail.accounts import Account, Server
from metomail.service import AccountService


class FakeSMTP:
    """Stands in for smtplib.SMTP_SSL: records what was handed to the server."""

    delivered: ClassVar[list] = []
    refused: ClassVar[dict] = {}

    def __init__(self, *a, **kw):
        pass

    def login(self, *a):
        pass

    def sendmail(self, from_addr, to_addrs, msg):
        # The bytes that go on the wire (the endpoint adds Bcc to the message
        # object afterwards, for the Sent copy).
        wire = message_from_bytes(msg, policy=policy.default)
        FakeSMTP.delivered.append((wire, list(to_addrs)))
        return dict(FakeSMTP.refused)  # smtplib returns the recipients it refused

    def quit(self):
        pass


ADA = Account(
    id="ada",
    email="ada@example.com",
    name="Ada",
    imap=Server("imap.example.com", 993, "ssl", "ada"),
    smtp=Server("smtp.example.com", 465, "ssl", "ada"),
    roles={"inbox": "INBOX", "sent": "Sent"},
)


@pytest.fixture
def api(app_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    ctx = app_client.app.state.ctx  # type: ignore[attr-defined]
    acct = ctx.accounts.save(Account(**{**ADA.__dict__}), imap_password="pw", smtp_password="pw")
    ctx.attach(acct)
    FakeSMTP.delivered, FakeSMTP.refused = [], {}
    monkeypatch.setattr(smtp.smtplib, "SMTP_SSL", FakeSMTP)
    # Same session, but a server error comes back as a 500 instead of raising here.
    client = TestClient(app_client.app, base_url="http://localhost", raise_server_exceptions=False)
    client.headers.update(app_client.headers)
    client.cookies = app_client.cookies
    return client


def post(client: TestClient, data: dict, **kw):
    return client.post("/api/accounts/ada/send", data={"data": json.dumps(data)}, **kw)


# --- 1. attachments never sent ---------------------------------------------------------------


def test_attachments_reach_the_smtp_server(api: TestClient) -> None:
    # mail.py:267 checks isinstance(value, fastapi.UploadFile), but request.form()
    # yields starlette.datastructures.UploadFile, its base class: never true.
    r = post(
        api,
        {"to": ["b@x.org"], "subject": "Invoice", "body": "attached"},
        files=[
            ("attachments", ("invoice.pdf", b"%PDF-1.4", "application/pdf")),
            ("attachments", ("notes.txt", b"hello", "text/plain")),
        ],
    )
    assert r.status_code == 200, r.text
    msg, _ = FakeSMTP.delivered[0]
    assert [a.get_filename() for a in msg.iter_attachments()] == ["invoice.pdf", "notes.txt"]


def test_oversized_attachments_are_refused(api: TestClient) -> None:
    big = b"x" * (smtp.MAX_ATTACHMENTS + 1)
    r = post(
        api,
        {"to": ["b@x.org"], "subject": "s", "body": "b"},
        files={"attachments": ("big.bin", big, "application/octet-stream")},
    )
    assert r.status_code == 413, f"{r.status_code}; messages sent: {len(FakeSMTP.delivered)}"


# --- 2. recipients silently dropped ---------------------------------------------------------


@pytest.mark.parametrize("field", ["bcc", "cc"])
@pytest.mark.parametrize(
    "entry",
    [
        # What the UI's autocomplete inserts (`${name} <${address}>`, unquoted) for a
        # contact whose display name is its address, or holds "@" or brackets.
        "bob@x.com <bob@x.com>",
        "support@acme.example via Helpdesk <bob@x.com>",
        "Bob [Sales] <bob@x.com>",
    ],
)
def test_one_odd_display_name_does_not_silently_drop_the_whole_field(
    api: TestClient, field: str, entry: str
) -> None:
    r = post(
        api,
        {
            "to": ["friend@example.org"],
            field: ["boss@example.org", entry],
            "subject": "s",
            "body": "b",
        },
    )
    if r.status_code == 200:
        _, rcpts = FakeSMTP.delivered[0]
        assert "boss@example.org" in rcpts and "bob@x.com" in rcpts, (
            f"reported as sent, but the server was only given {rcpts}"
        )
    else:
        assert r.status_code == 400, r.text


def test_recipients_the_server_refused_are_reported(api: TestClient) -> None:
    FakeSMTP.refused = {"anna@exmaple.org": (550, b"5.1.1 No such user")}
    r = post(api, {"to": ["friend@example.org", "anna@exmaple.org"], "subject": "s", "body": "b"})
    assert r.status_code == 200, r.text
    assert r.json()["refused"] == ["anna@exmaple.org"]


# --- 3. inputs that end in a 500 -------------------------------------------------------------


@pytest.mark.parametrize(
    "data",
    [
        # An internationalised address passes _ADDR_RE, then cannot be serialised.
        {"to": ["müller@example.de"], "subject": "s"},
        # Type confusion in the JSON the endpoint accepts.
        {"to": ["a@b.co"], "in_reply_to": 5},
        {"to": ["a@b.co"], "references": ["<a@b.c>"]},
    ],
    ids=["eai-address", "int-in-reply-to", "list-references"],
)
def test_bad_input_gets_a_clear_error_not_a_500(api: TestClient, data: dict) -> None:
    r = post(api, {"body": "b", **data})
    assert r.status_code != 500, "Internal Server Error"


# --- 4. 8-bit body without BODY=8BITMIME ----------------------------------------------------


class CaptureSMTP(smtplib.SMTP):
    """A real smtplib client (so send_message's own logic runs) that captures
    the envelope instead of talking to a server."""

    def __init__(self, features: dict[str, str]):
        super().__init__()  # no host: no connection
        self.ehlo_resp = b"ok"
        self.esmtp_features = features
        self.captured: tuple[bytes, tuple] | None = None

    def sendmail(self, from_addr, to_addrs, msg, mail_options=(), rcpt_options=()):
        self.captured = (msg, tuple(mail_options))
        return {}


def _send_with(monkeypatch: pytest.MonkeyPatch, conn: CaptureSMTP, out: smtp.Outgoing):
    @contextlib.contextmanager
    def session(server, password, timeout=30):
        yield conn

    monkeypatch.setattr(smtp, "session", session)

    class Accts:
        def credential(self, account, kind):
            return "pw"

    msg, _refused = smtp.send(Account(**{**ADA.__dict__}), Accts(), out)  # type: ignore[arg-type]
    return msg


def test_8bit_body_is_declared_or_encoded(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = CaptureSMTP({"8bitmime": "", "smtputf8": ""})
    _send_with(
        monkeypatch, conn, smtp.Outgoing(to=["b@x.org"], subject="Hi", body="Grüße aus Köln\n")
    )
    assert conn.captured is not None
    data, options = conn.captured
    assert data.isascii() or "BODY=8BITMIME" in options, (
        f"8-bit body sent with MAIL options {options}"
    )


# --- 5. message/rfc822 attachments ----------------------------------------------------------

INNER = (
    b"From: carol@example.org\r\nTo: ada@example.com\r\nSubject: Original contract\r\n"
    b"Message-ID: <inner@example.org>\r\n\r\nPlease sign.\r\n"
)


def test_an_attached_eml_is_not_base64_encoded_message_rfc822() -> None:
    # Browsers upload .eml files as message/rfc822; RFC 2046 5.2.1 allows only
    # 7bit/8bit/binary for that type. metomail's own reader then loses it.
    msg = smtp.build(
        ADA,
        smtp.Outgoing(
            to=["b@x.org"],
            body="see attached",
            attachments=[("contract.eml", INNER, "message/rfc822")],
        ),
    )
    [att] = list(msg.iter_attachments())
    assert att["Content-Transfer-Encoding"] not in ("base64", "quoted-printable")
    raw = mime.parse_raw(msg.as_bytes())
    assert [a["filename"] for a in mime.list_attachments(raw)] == ["contract.eml"]


def test_a_received_attached_email_can_be_forwarded() -> None:
    # Forward fetches the original's attachments from this listing; an email
    # attached as message/rfc822 is not in it (is_multipart() is True for it).
    outer = EmailMessage()
    outer["From"], outer["To"], outer["Subject"] = "x@y.org", "ada@example.com", "FW: contract"
    outer.set_content("Forwarding as attachment")
    outer.add_attachment(message_from_bytes(INNER, policy=policy.default), filename="contract.eml")
    raw = mime.parse_raw(outer.as_bytes())
    listing = mime.list_attachments(raw)
    [eml] = [a for a in listing if a["filename"] == "contract.eml"]
    assert not eml["nested"] and eml["content_type"] == "message/rfc822"
    part = mime.get_part(raw, eml["index"])
    assert part is not None
    data = mime.part_bytes(part)
    assert b"Subject: Original contract" in data and b"Please sign." in data
    assert mime.attachment_name(part) == "contract.eml"


def test_attachments_inside_an_attached_email_are_marked_nested() -> None:
    inner = EmailMessage()
    inner["From"], inner["Subject"] = "carol@example.org", "Signed: contract / v2"
    inner.set_content("Signed copy attached")
    inner.add_attachment(b"%PDF-1.4", maintype="application", subtype="pdf", filename="c.pdf")
    outer = EmailMessage()
    outer["From"], outer["Subject"] = "x@y.org", "FW"
    outer.set_content("see attached")
    outer.add_attachment(b"top", maintype="text", subtype="plain", filename="top.txt")
    outer.add_attachment(inner)  # no file name: named after its subject
    listing = mime.list_attachments(mime.parse_raw(outer.as_bytes()))
    assert [(a["filename"], a["nested"]) for a in listing] == [
        ("top.txt", False),
        ("Signed contract v2.eml", False),
        ("c.pdf", True),
    ]


# --- checked and sound (green) ---------------------------------------------------------------


def test_sound_bcc_never_on_the_wire(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = CaptureSMTP({"8bitmime": ""})
    msg = _send_with(
        monkeypatch, conn, smtp.Outgoing(to=["b@x.org"], bcc=["secret@x.org"], body="hi")
    )
    assert conn.captured is not None
    assert b"secret@x.org" not in conn.captured[0]
    assert msg["Bcc"] is None


def test_sound_sent_copy_spooled_with_bcc_and_ids(api: TestClient) -> None:
    r = post(
        api,
        {
            "to": ["b@x.org"],
            "bcc": ["secret@x.org"],
            "subject": 'Grüße, "Ünal"',
            "body": "x",
            "in_reply_to": "<p@x.org>",
            "references": "<gp@x.org> <p@x.org>",
        },
    )
    assert r.status_code == 200, r.text
    ctx = api.app.state.ctx  # type: ignore[attr-defined]
    [eml] = list((ctx.accounts.dir("ada") / "outbox").glob("*.eml"))
    copy = message_from_bytes(eml.read_bytes(), policy=policy.default)
    assert copy["Bcc"] == "secret@x.org"
    assert copy["Message-ID"] == r.json()["message_id"]
    assert copy["References"] == "<gp@x.org> <p@x.org>" and copy["In-Reply-To"] == "<p@x.org>"
    assert copy["Date"] and str(copy["Subject"]) == 'Grüße, "Ünal"'
    wire, _ = FakeSMTP.delivered[0]
    assert wire["Bcc"] is None


def test_sound_long_lines_are_encoded() -> None:
    msg = smtp.build(ADA, smtp.Outgoing(to=["b@x.org"], body="a" * 5000 + "\n" + "ü" * 3000))
    assert max(len(line) for line in msg.as_bytes().split(b"\n")) <= 998


def test_sound_header_injection_refused(api: TestClient) -> None:
    for data in (
        {"to": ["a@b.co"], "subject": "x\r\nBcc: evil@x.org"},
        {"to": ["a@b.co"], "subject": "x" + chr(0x2028) + "y"},  # 400, if with an odd message
        {"to": ["a@b.co\r\nBcc: evil@x.org"]},
        {"to": ["a@b.co"], "in_reply_to": "<a@b>\r\nBcc: evil@x.org"},
        {"to": ["a@b.co"], "references": "<a@b> <c@d>\r\nBcc: evil@x.org"},
    ):
        assert post(api, {"body": "b", **data}).status_code == 400, data
    assert FakeSMTP.delivered == []


def test_sound_non_ascii_names_encoded_per_rfc2047_2231() -> None:
    acct = Account(**{**ADA.__dict__, "name": "Ünal Çelik, PhD"})
    msg = smtp.build(
        acct,
        smtp.Outgoing(
            to=["b@x.org"],
            subject="Toplantı ğüş",
            body="b",
            attachments=[("../../Größe rapor.pdf", b"%PDF", "application/pdf")],
        ),
    )
    wire = msg.as_bytes()
    assert wire.split(b"\n\n")[0].isascii()  # headers are 7-bit
    assert b"filename*" in wire  # RFC 2231
    back = message_from_bytes(wire, policy=policy.default)
    assert back["From"].addresses[0].display_name == "Ünal Çelik, PhD"
    assert str(back["Subject"]) == "Toplantı ğüş"
    assert [a.get_filename() for a in back.iter_attachments()] == ["Größe rapor.pdf"]


def test_a_long_reply_body_can_be_sent(api: TestClient) -> None:
    # Quoting a long message (a log, a big thread): the JSON part is over
    # Starlette's default 1 MB max_part_size for non-file fields.
    r = post(api, {"to": ["b@x.org"], "subject": "Re: log", "body": "> " + "x" * 1_100_000})
    assert r.status_code == 200, f"{r.status_code} {r.text[:120]}"


# --- what a reply or forward quotes and threads on (needs notmuch) ---------------------------

needs_notmuch = pytest.mark.skipif(not shutil.which("notmuch"), reason="needs notmuch")


@needs_notmuch
def test_an_html_only_message_offers_its_text_for_quoting(tmp_path: Path) -> None:
    from tests.test_hostile_mail import _deliver, _service

    svc = _service(tmp_path)
    _deliver(
        svc,
        b"From: Bob <bob@example.org>\r\nTo: me@example.com\r\nSubject: Q4\r\n"
        b"Message-ID: <q4@example.org>\r\nMIME-Version: 1.0\r\n"
        b"Content-Type: text/html; charset=utf-8\r\n\r\n"
        b"<p>Revenue is up 12%&nbsp;this quarter.</p><p>Thanks,<br>Bob</p>\r\n",
    )
    found = svc.get_message("q4@example.org")
    assert found is not None
    [message] = found["messages"]
    assert "Revenue" in message["body_html"]
    assert message["body_text"] == "Revenue is up 12% this quarter.\n\nThanks,\nBob"


@needs_notmuch
def test_a_reply_carries_the_whole_references_chain(tmp_path: Path) -> None:
    from tests.test_hostile_mail import _deliver, _service

    svc = _service(tmp_path)
    many = " ".join(f"<r{i}@example.org>" for i in range(30))
    _deliver(
        svc,
        b"From: a@example.org\r\nTo: me@example.com\r\nSubject: Re: plan\r\n"
        b"Message-ID: <p@example.org>\r\nIn-Reply-To: <gp@example.org>\r\n"
        b"References: <root@example.org> junk <gp@example.org>\r\n\r\nok\r\n",
        b"From: a@example.org\r\nTo: me@example.com\r\nSubject: Re: long\r\n"
        b"Message-ID: <long@example.org>\r\nReferences: " + many.encode() + b"\r\n\r\nok\r\n",
        b"From: a@example.org\r\nTo: me@example.com\r\nSubject: new\r\n"
        b"Message-ID: <solo@example.org>\r\nIn-Reply-To: <before@example.org>\r\n\r\nok\r\n",
    )
    assert svc.reply_references("p@example.org") == (
        "<root@example.org> <gp@example.org> <p@example.org>"
    )
    refs = svc.reply_references("long@example.org").split()
    assert len(refs) == 20 and refs[0] == "<r0@example.org>"
    assert refs[-2:] == ["<r29@example.org>", "<long@example.org>"]
    assert svc.reply_references("solo@example.org") == "<before@example.org> <solo@example.org>"
    assert svc.reply_references("notmuch-sha1-abc") == ""


# --- round-5 review of this change -------------------------------------------------------------


def _with_raw(raw: bytes) -> SimpleNamespace:
    return SimpleNamespace(nm=SimpleNamespace(raw=lambda _id: raw))


def test_a_hostile_references_header_cannot_stall_a_reply() -> None:
    # One "<" and 100 000 "@": the first id pattern took ~43 s on this, holding
    # the GIL, so every request and sync waited.
    raw = b"Message-ID: <p@x.example>\r\nReferences: <" + b"@" * 100_000 + b"\r\n\r\nbody\r\n"
    started = time.perf_counter()
    refs = AccountService.reply_references(_with_raw(raw), "p@x.example")  # type: ignore[arg-type]
    assert refs == "<p@x.example>"
    assert time.perf_counter() - started < 1.0


def test_overlong_ids_stay_out_of_references() -> None:
    long_id = "a" * 3000 + "@x.example"
    raw = (
        b"Message-ID: <p@x.example>\r\nReferences: <"
        + long_id.encode()
        + b"> <ok@x.example>\r\n\r\nbody\r\n"
    )
    refs = AccountService.reply_references(_with_raw(raw), "p@x.example")  # type: ignore[arg-type]
    assert refs == "<ok@x.example> <p@x.example>"


def _nested(depth: int, payload: bytes) -> bytes:
    body = b"Content-Type: text/plain\r\n\r\n" + payload
    for i in range(depth):
        body = (
            b"Content-Type: message/rfc822\r\nContent-Disposition: attachment\r\n\r\n"
            b"Subject: level %d\r\n" % i
        ) + body
    return (
        b"From: a@b.example\r\nMessage-ID: <n@b.example>\r\nMIME-Version: 1.0\r\n"
        b"Content-Type: multipart/mixed; boundary=b\r\n\r\n--b\r\n"
        b"Content-Type: text/plain\r\n\r\nhi\r\n--b\r\n" + body + b"\r\n--b--\r\n"
    )


def test_deeply_nested_attached_emails_are_listed_once_without_crashing() -> None:
    raw = mime.parse_raw(_nested(260, b"x\r\n"))
    listing = mime.list_attachments(raw)
    assert [a["filename"] for a in listing] == ["level 259.eml"]
    part = mime.get_part(raw, listing[0]["index"])
    assert part is not None
    mime.part_bytes(part)  # too deep to serialise: empty, not a RecursionError


def test_listing_nested_attached_emails_takes_linear_time() -> None:
    raw = mime.parse_raw(_nested(120, (b"A" * 76 + b"\r\n") * 40_000))  # ~3 MB
    started = time.perf_counter()
    [eml] = mime.list_attachments(raw)
    assert time.perf_counter() - started < 1.0
    assert eml["size"] > 3_000_000


def test_files_inside_an_inline_email_are_forwarded() -> None:
    # mutt marks a forwarded email inline: it is shown, not listed as a file,
    # so the files inside it must not be flagged as carried by it.
    raw = mime.parse_raw(
        b"From: a@b.example\r\nMessage-ID: <f@b.example>\r\nMIME-Version: 1.0\r\n"
        b"Content-Type: multipart/mixed; boundary=o\r\n\r\n"
        b"--o\r\nContent-Type: text/plain\r\n\r\nsee below\r\n"
        b"--o\r\nContent-Type: message/rfc822\r\nContent-Disposition: inline\r\n\r\n"
        b"Subject: contract\r\nMIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary=i\r\n\r\n"
        b"--i\r\nContent-Type: text/plain\r\n\r\nattached\r\n"
        b"--i\r\nContent-Type: application/pdf\r\nContent-Disposition: attachment; filename=c.pdf\r\n"
        b"Content-Transfer-Encoding: base64\r\n\r\nJVBERi0=\r\n--i--\r\n"
        b"--o--\r\n"
    )
    assert [(a["filename"], a["nested"]) for a in mime.list_attachments(raw)] == [("c.pdf", False)]


@pytest.mark.parametrize("address", ["jan@straße.de", "x@ςa.gr"])
def test_a_domain_idna_2003_would_change_is_refused(address: str) -> None:
    # Python's IDNA 2003 codec sends straße.de to strasse.de, another domain.
    with pytest.raises(smtp.SendError, match="not supported"):
        smtp.parse_addresses([address])
    assert smtp.parse_addresses(["jan@MÜNCHEN.de"]) == ["jan@xn--mnchen-3ya.de"]


@pytest.mark.parametrize("brk", [" ", "\x0b", "\x85", "\x1c"])
def test_any_line_break_in_the_subject_is_an_input_error(brk: str) -> None:
    out = smtp.Outgoing(to=["a@b.example"], subject=f"Re: a{brk}b", body="x")
    with pytest.raises(smtp.SendError, match="single line"):
        out.validate()


def test_an_attached_email_with_overlong_lines_goes_as_a_file() -> None:
    inner = b"From: c@x.org\r\nSubject: wide\r\n\r\n" + b"x" * 2000 + b"\r\n"
    msg = smtp.build(
        ADA, smtp.Outgoing(to=["b@x.org"], attachments=[("wide.eml", inner, "message/rfc822")])
    )
    [att] = list(msg.iter_attachments())
    assert att.get_content_type() == "application/octet-stream"
    assert max(len(line) for line in msg.as_bytes().split(b"\n")) <= 998


# --- third review: hostile headers inside attached emails, odd ids and domains -------------------


def _outer(inner_headers: bytes) -> bytes:
    # A real PDF next to an attached email whose headers a sender wrote.
    return (
        b"From: a@b.example\r\nMIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary=b\r\n\r\n"
        b"--b\r\nContent-Type: application/pdf\r\nContent-Disposition: attachment; filename=real.pdf\r\n"
        b"Content-Transfer-Encoding: base64\r\n\r\nJVBERi0=\r\n"
        b"--b\r\nContent-Type: message/rfc822\r\nContent-Disposition: attachment\r\n\r\n"
        + inner_headers
        + b"\r\nbody\r\n--b--\r\n"
    )


def test_600_parens_in_an_attached_emails_header_do_not_hide_the_files() -> None:
    # The size estimate parsed every header; the address parser recurses per
    # "(", and the whole listing failed with a 500 (real.pdf included).
    raw = mime.parse_raw(_outer(b"To: " + b"(" * 600 + b"\r\n"))
    names = [a["filename"] for a in mime.list_attachments(raw)]
    assert "real.pdf" in names


def test_listing_an_attached_email_with_a_long_address_list_is_fast() -> None:
    raw = mime.parse_raw(_outer(b"To: " + b"a@b," * 80_000 + b"\r\n"))
    started = time.perf_counter()
    mime.list_attachments(raw)
    assert time.perf_counter() - started < 1.0


def test_many_headers_in_an_attached_email_list_fast() -> None:
    raw = mime.parse_raw(_outer(b"To:a@b\r\n" * 80_000))  # 640 KB
    started = time.perf_counter()
    mime.list_attachments(raw)
    assert time.perf_counter() - started < 1.0


@pytest.mark.parametrize("bad", ["<@x.example>", "<x.example@>", "<@>"])
def test_a_reply_to_a_message_with_a_broken_reference_can_be_sent(bad: str) -> None:
    # An id sending refuses made the whole reply unsendable.
    raw = (
        b"Message-ID: <p@x.example>\r\nReferences: "
        + bad.encode()
        + b" <ok@x.example>\r\n\r\nb\r\n"
    )
    refs = AccountService.reply_references(_with_raw(raw), "p@x.example")  # type: ignore[arg-type]
    out = smtp.Outgoing(
        to=["a@b.example"], subject="Re: x", in_reply_to="<p@x.example>", references=refs
    )
    out.validate()


@pytest.mark.parametrize("address", ["jan@münchen.DE", "jan@Bücher.Example.com"])
def test_an_idn_with_an_uppercase_ascii_label_is_sent(address: str) -> None:
    assert smtp.parse_addresses([address])[0].lower().startswith("jan@xn--")


def test_a_malformed_attached_email_is_an_input_error_not_a_500() -> None:
    inner = b"From: c@x.org\r\nTo: " + b"(" * 600 + b"\r\nSubject: s\r\n\r\nbody\r\n"
    out = smtp.Outgoing(to=["b@x.org"], attachments=[("bad.eml", inner, "message/rfc822")])
    with pytest.raises(smtp.SendError, match="put together"):
        smtp.send(ADA, SimpleNamespace(credential=lambda *a: "pw"), out)  # type: ignore[arg-type]


# --- fourth review: what else a sender's headers could do ---------------------------------------


def _outer_with_part(inner_part_headers: bytes, inner_subject: bytes = b"s") -> bytes:
    return (
        b"From: a@b.example\r\nMIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary=b\r\n\r\n"
        b"--b\r\nContent-Type: application/pdf\r\nContent-Disposition: attachment; filename=real.pdf\r\n"
        b"Content-Transfer-Encoding: base64\r\n\r\nJVBERi0=\r\n"
        b"--b\r\nContent-Type: message/rfc822\r\nContent-Disposition: attachment\r\n\r\n"
        b"Subject: " + inner_subject + b"\r\nMIME-Version: 1.0\r\n"
        b"Content-Type: multipart/mixed; boundary=i\r\n\r\n"
        b"--i\r\n" + inner_part_headers + b"\r\nx\r\n--i--\r\n\r\n--b--\r\n"
    )


def test_nested_comments_in_one_part_do_not_hide_the_other_files() -> None:
    raw = mime.parse_raw(
        _outer_with_part(b"Content-Disposition: attachment " + b"(" * 1000 + b"\r\n")
    )
    names = [a["filename"] for a in mime.list_attachments(raw)]
    assert "real.pdf" in names


def test_an_attached_emails_long_subject_is_named_cheaply() -> None:
    raw = mime.parse_raw(
        _outer_with_part(b"Content-Type: text/plain\r\n", b"=?utf-8?q?a?= " * 16_000)
    )
    before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    started = time.perf_counter()
    listing = mime.list_attachments(raw)
    assert time.perf_counter() - started < 1.0
    # ru_maxrss is KB on Linux (the test image); 1.7 GB before this change
    assert (resource.getrusage(resource.RUSAGE_SELF).ru_maxrss - before) // 1024 < 200
    [eml] = [a for a in listing if a["content_type"] == "message/rfc822"]
    assert eml["filename"].startswith("aaaa") and len(eml["filename"]) <= 84


def test_an_attached_emails_encoded_subject_names_it() -> None:
    raw = mime.parse_raw(
        _outer_with_part(b"Content-Type: text/plain\r\n", b"=?utf-8?q?=C3=96deme?=")
    )
    [eml] = [a for a in mime.list_attachments(raw) if a["content_type"] == "message/rfc822"]
    assert eml["filename"] == "Ödeme.eml"


@pytest.mark.parametrize("own", ["1234@", "@abc"])
def test_a_message_id_sending_refuses_gives_no_references(own: str) -> None:
    raw = f"Message-ID: <{own}>\r\n\r\nb\r\n".encode()
    assert AccountService.reply_references(_with_raw(raw), own) == ""  # type: ignore[arg-type]


def test_deeply_nested_json_is_a_400(api: TestClient) -> None:
    r = api.post("/api/accounts/ada/send", data={"data": "[" * 100_000 + "]" * 100_000})
    assert r.status_code == 400, r.status_code


# --- 6. on the wire, against a real SMTP conversation (browser round, December 2026) ----------


class _SMTPHandler(socketserver.StreamRequestHandler):
    def reply(self, line: str) -> None:
        self.wfile.write(line.encode() + b"\r\n")

    def handle(self) -> None:
        srv: LocalSMTP = self.server  # type: ignore[assignment]
        self.reply("220 local ESMTP")
        while line := self.rfile.readline():
            verb = line[:4].upper()
            if verb in (b"EHLO", b"HELO"):
                self.reply("250-local\r\n250-SIZE 52428800\r\n250 AUTH PLAIN LOGIN")
            elif verb == b"AUTH":
                self.reply("235 ok")
            elif verb == b"DATA":
                self.reply("354 go ahead")
                data = b""
                while (chunk := self.rfile.readline()) not in (b".\r\n", b""):
                    data += chunk[1:] if chunk.startswith(b"..") else chunk
                srv.received.append(data)
                time.sleep(srv.answer_after)
                if srv.hang_up:
                    return
                self.reply(srv.answer)
            elif verb == b"QUIT":
                time.sleep(srv.quit_after)
                self.reply("221 bye")
                return
            else:
                self.reply("250 ok")


class LocalSMTP(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _SMTPHandler)
        self.received: list[bytes] = []
        self.answer = "250 queued"
        self.answer_after = self.quit_after = 0.0
        self.hang_up = False


@pytest.fixture
def local_smtp():
    server = LocalSMTP()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


def _send_to(server: LocalSMTP, out: smtp.Outgoing):
    class Accts:
        def credential(self, account, kind):
            return "pw"

    account = Account(
        **{**ADA.__dict__, "smtp": Server("127.0.0.1", server.server_address[1], "none", "ada")}
    )
    return smtp.send(account, Accts(), out)  # type: ignore[arg-type]


def test_a_body_line_starting_with_from_reaches_recipients_unchanged(local_smtp) -> None:
    # smtplib's send_message flattens with mbox quoting: ">From Monday on".
    _send_to(local_smtp, smtp.Outgoing(to=["b@x.org"], body="Hi,\nFrom Monday on: 10:00.\n"))
    [data] = local_smtp.received
    body = message_from_bytes(data, policy=policy.default).get_content()
    assert "\nFrom Monday on: 10:00." in body, body


def test_a_slow_answer_to_the_message_is_waited_for(
    local_smtp, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The server scans the message before it answers; giving up first reported
    # a delivered message as failed, and the retry delivered it twice.
    monkeypatch.setattr("metomail.imap.TIMEOUT", 0.3)
    local_smtp.answer_after = 1.0
    _msg, refused = _send_to(local_smtp, smtp.Outgoing(to=["b@x.org"], body="scan me"))
    assert len(local_smtp.received) == 1 and refused == []


def test_the_usual_timeout_is_back_for_quit(local_smtp, monkeypatch: pytest.MonkeyPatch) -> None:
    session = smtp.session
    monkeypatch.setattr(smtp, "session", lambda s, p: session(s, p, timeout=0.5))
    local_smtp.quit_after = 30
    started = time.monotonic()
    _send_to(local_smtp, smtp.Outgoing(to=["b@x.org"], body="hi"))
    assert time.monotonic() - started < 5


def test_a_refusal_reads_as_the_servers_answer(local_smtp) -> None:
    local_smtp.answer = "451 4.3.0 Temporary failure, try again"
    with pytest.raises(smtp.SendError) as err:
        _send_to(local_smtp, smtp.Outgoing(to=["b@x.org"], body="hi"))
    assert str(err.value) == "127.0.0.1 refused the message: 451 4.3.0 Temporary failure, try again"


def test_a_connection_lost_after_the_message_may_have_delivered_it(local_smtp) -> None:
    local_smtp.hang_up = True
    with pytest.raises(smtp.SendError) as err:
        _send_to(local_smtp, smtp.Outgoing(to=["b@x.org"], body="hi"))
    assert err.value.kind == "uncertain" and "may have been sent" in str(err.value)
    assert "Bad file descriptor" not in str(err.value)


def test_display_names_reach_the_headers(api: TestClient) -> None:
    # Every name was dropped: "Doe, John" went out as john@acme.example.
    r = post(
        api,
        {
            "to": [
                '"Doe, John" <john@acme.example>',
                "Zoë Ünal <zoe@acme.example>",
                "support@acme.example via Helpdesk <help@acme.example>",
                "plain@x.org",
                "same@x.org <same@x.org>",
            ],
            "cc": ['"O\'Brien, Pat \\"PJ\\" (Legal)" <pat@acme.example>', "Persian‌Name <p@x.org>"],
            "bcc": ["Secret Person <secret@x.org>"],
            "subject": "s",
            "body": "b",
        },
    )
    assert r.status_code == 200, r.text
    wire, rcpts = FakeSMTP.delivered[0]
    assert rcpts == [
        "john@acme.example",
        "zoe@acme.example",
        "help@acme.example",
        "plain@x.org",
        "same@x.org",
        "pat@acme.example",
        "p@x.org",
        "secret@x.org",
    ]
    names = [(a.display_name, a.addr_spec) for a in wire["To"].addresses]
    assert names == [
        ("Doe, John", "john@acme.example"),
        ("Zoë Ünal", "zoe@acme.example"),
        ("support@acme.example via Helpdesk", "help@acme.example"),
        ("", "plain@x.org"),
        ("", "same@x.org"),
    ]
    cc = [(a.display_name, a.addr_spec) for a in wire["Cc"].addresses]
    assert cc == [('O\'Brien, Pat "PJ" (Legal)', "pat@acme.example"), ("Persian‌Name", "p@x.org")]
    assert wire["Bcc"] is None


def test_a_line_break_in_a_display_name_cannot_add_a_header(api: TestClient) -> None:
    r = post(
        api,
        {"to": ["Evil\r\nBcc: spy@x.org <a@b.org>"], "subject": "s", "body": "b"},
    )
    assert r.status_code == 200, r.text
    wire, rcpts = FakeSMTP.delivered[0]
    assert rcpts == ["a@b.org"] and wire["Bcc"] is None
    assert [a.addr_spec for a in wire["To"].addresses] == ["a@b.org"]
