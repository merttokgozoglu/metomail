"""Sender-controlled mail that cost unbounded memory, CPU or stack.

From the robustness audit (2026-12-07); each test failed before its fix.
"""

from __future__ import annotations

import base64
import contextlib
import os
import shutil
import time
import uuid
from pathlib import Path

import pytest

from metomail import mime, service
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


def _related(refs: int, image: bytes, mid: str) -> bytes:
    b64 = base64.encodebytes(image).decode()
    return (
        "From: s@evil.test\r\nTo: me@example.com\r\nSubject: pictures\r\n"
        f"Message-ID: <{mid}>\r\nMIME-Version: 1.0\r\n"
        'Content-Type: multipart/related; boundary="B"\r\n\r\n'
        "--B\r\nContent-Type: text/html; charset=utf-8\r\n\r\n"
        + '<img src="cid:pic@x">'
        * refs
        + "\r\n--B\r\nContent-Type: image/png\r\nContent-ID: <pic@x>\r\n"
        "Content-Transfer-Encoding: base64\r\n\r\n" + b64 + "\r\n--B--\r\n"
    ).encode()


def _html_only(body: str, mid: str) -> bytes:
    return (
        "From: s@evil.test\r\nTo: me@example.com\r\nSubject: snippet\r\n"
        f"Message-ID: <{mid}>\r\nMIME-Version: 1.0\r\n"
        "Content-Type: text/html; charset=utf-8\r\n\r\n" + body + "\r\n"
    ).encode()


@needs_notmuch
def test_one_image_referenced_thousands_of_times_is_inlined_within_a_budget(tmp_path: Path) -> None:
    svc = _service(tmp_path)
    _deliver(
        svc,
        _related(2000, os.urandom(32 * 1024), "amp@evil.test"),
        _related(3, b"\x89PNG small", "ok@example.test"),
    )
    hostile = svc.get_message("amp@evil.test")["messages"][0]["body_html"]  # type: ignore[index]
    assert len(hostile) < mime.MAX_INLINED + 200_000  # was 87 MB
    normal = svc.get_message("ok@example.test")["messages"][0]["body_html"]  # type: ignore[index]
    assert normal.count("data:image/png;base64,") == 3


@pytest.mark.parametrize(
    "hostile",
    [
        "<" * 200_000,
        "<style>" * 30_000,
        "<a<b" * 50_000,
        "<!--" * 50_000,
        "<!-->" * 40_000,
        "<title></title" * 15_000,
        "<blockquote>" * 20_000,
        "<blockquote type=cite>" * 20_000,
        "</blockquote" * 20_000,
        '<a "' * 50_000,
        "<a x='" * 50_000,
        "<a x=" * 50_000 + "'",
        "<a" + " x='y'" * 40_000,
        "<a x" + "=" * 200_000,
        "<a x=" + " " * 200_000,
        "<svg><title/>" * 20_000,
        "<textarea>" * 20_000,
        "<a =" * 50_000,
        "<a" + " x" * 100_000,
        "<a x" + " " * 200_000 + "y",
        "&#" + "0" * 200_000,
        "&#" * 100_000,
        "</a><a>" * 30_000,
        "<!x" * 60_000,
        "</" * 100_000,
    ],
)
def test_html_to_text_is_linear(hostile: str) -> None:
    started = time.process_time()
    service.html_to_text(hostile)
    service.html_to_text(hostile, quotes=False)
    service._snippet_text([_part("html", hostile)])
    assert time.process_time() - started < 1.0  # quadratic took 16 s on 200 KB


def test_html_to_text_keeps_only_visible_text() -> None:
    markup = (
        "<p>Hello&nbsp;<b>world</b></p><STYLE type=x>p{}</style >"
        "<script>alert(1)</script>after<style>never closed"
    )
    assert service.html_to_text(markup) == "Hello world\nafter"


@pytest.mark.parametrize(
    ("markup", "text"),
    [
        # Outlook's settings; 42 % of the live inbox's HTML mail began with "96".
        ("<!--[if mso]><xml><o:PixelsPerInch>96</o:PixelsPerInch></xml><![endif]-->Hi", "Hi"),
        ("<!--[if !mso]><!-->Shown elsewhere<!--<![endif]-->", "Shown elsewhere"),
        ("<head><TITLE>$title</TITLE ></head><body>Dear you", "Dear you"),
        ("a<!-->b<!--->c<!-- x --!>d<!-- <b>y</b> > -->e", "abcde"),
        ("a<!-- never closed <b>b</b>", "a"),
        ("<titles>a</titles><styled>b", "ab"),
        # React puts a comment between any two pieces of a text.
        (
            "<p>You paid $<!-- -->12<!-- -->.<!-- -->50</p>https://x.test/<!-- -->7<!-- -->?k",
            "You paid $12.50\nhttps://x.test/7?k",
        ),
        # Lower-casing makes "\u0130" two characters: the cut after it was off.
        ("\u0130\u0130\u0130\u0130<style>p{}</style>\u0130yi", "\u0130\u0130\u0130\u0130 \u0130yi"),
        ("a<\u017ftyle>b", "a<\u017ftyle>b"),  # no tag, for a browser
        # A tag within a word, and what stands apart without a line of its own.
        ("Hi <b>Ann</b>, <a href=x>x.test</a>, <span>1</span>5.", "Hi Ann, x.test, 15."),
        ("<tr><td>Total</td><td>5</td></tr><tr><td>Tax</td></tr>", "Total 5\nTax"),
        (
            "Hi<br>there<br/>you<div>all</div><ul><li>1</li><li>2</li></ul>",
            "Hi\nthere\nyou\nall\n1\n2",
        ),
        # What only looks like the start of something, in a tag's attribute.
        ('a<a title="<!-- x">b</a>c', "abc"),
        ("a<img alt='<title>'>b<img alt=\"it's > <style>\">c", "a b c"),
        ("a<img alt = '>' src=x>b<a href=it's>c</a><a href=\"\">d", "a bc d"),
        ("a<svg><title/><path/></svg>b<svg><title>t</title></svg>c", "ab c"),
        ("a<svg/><title/>b</title>c", "a c"),
        ("a<svg><style>p{}</svg>b<style>p{}</svg>c", "a b"),
        ("a<!--!>b-->c", "ac"),
        ("1 < 2 <3 <> & 4 &lt;b&gt;", "1 < 2 <3 <> & 4 <b>"),
        ("a<!DOCTYPE html><?xml x?><![endif]></>b", "ab"),
        ('a<a href="never closed>b</a>', "a"),
        ("a<b", "a"),
        ("a<B x='>y", "a"),
        ("a<fieldset>b", "a b"),
        ('a</\u00e9>b</\u015eirket c=">">d', 'ab">d'),  # comments, for a browser
        ('a<b =">b</b>c<i x = y ="z>">d', 'abc">d'),
        ("a<b x='>'y=z\"w>b", "ab"),
        ('a<br/=">">b', 'a\n">b'),
        (
            "a<textarea><!-- &lt;b&gt;</textarea>b<xmp><b></xmp>c<iframe><!--</iframe>d",
            "a <!-- <b> b <b> c d",
        ),
        ("<xmp>&lt;&#65;</xmp>", "&lt;&#65;"),
        ("a<noembed><!--</noembed>b<noframes>x</noframes>c<textarea>d", "a b c d"),
        ("Dear you,</br>12 is on</br>its way", "Dear you,\n12 is on\nits way"),
        ("<a href=x><span>Yes</span></a><a href=y>No</a>, <a>1</a>2", "Yes No, 12"),
        ("<a href='x'><b>Q3</b></a><a id=b href=\"x\">-report</a><a href=y>!</a>", "Q3-report !"),
        ("<span style='display: block'>1</span><span style=\"x:y;display:flex\">2</span>", "1 2"),
        ("<b style='display : grid'>1</b>2<b>3</b>4", "1 234"),
        ("<b style=display:block>1<b>2</b>3</b>4<i style=display:block></i>", "123 4"),
        ("a<title\x0b>b</title>c<title>d</title-x>e</title\f>f", "abc f"),
        ("a<svg><title>b</svg-x>c</svg>d", "a d"),
        ("<details><summary>a</summary>b</details><fieldset><legend>c</legend>d", "a b c d"),
        (
            "a&#" + "9" * 5000 + ";b&#" + "0" * 5000 + "65;&#0;&#65 &#x41;&#;",
            "a\ufffdbA\ufffdA A&#;",
        ),
        ("a<!b", "a"),
        ("a</style>b</title>c", "abc"),
        ("a<style>p{}</styles>b</style>c", "a c"),
    ],
)
def test_html_to_text_shows_what_a_browser_would(markup: str, text: str) -> None:
    assert service.html_to_text(markup) == text


def _part(kind: str, content: str, filename: str = "") -> dict:
    part = {"content-type": f"text/{kind}", "content": content}
    return part | ({"content-disposition": "inline", "filename": filename} if filename else {})


def _multi(kind: str, *parts: dict) -> dict:
    return {"content-type": f"multipart/{kind}", "content": list(parts)}


def _mail(body: dict) -> dict:
    """An email that is a part of another one, shown in it."""
    inner = [{"headers": {"Subject": "s"}, "body": [body]}]
    return {"content-type": "message/rfc822", "content-disposition": "inline", "content": inner}


FOOTER = _part("plain", "--\nList")
PICTURE = _part("html", "<img src=x>")


@pytest.mark.parametrize(
    ("body", "snippet"),
    [
        # Of two forms of a body, the one the reader shows.
        (
            _multi("alternative", _part("plain", "*****\nhttps://x/1"), _part("html", "<p>New")),
            "New",
        ),
        (_multi("alternative", _part("plain", "Words"), PICTURE), "Words"),
        (
            _multi("mixed", _multi("alternative", _part("plain", "Words"), PICTURE), FOOTER),
            "Words -- List",
        ),
        (
            _multi(
                "mixed",
                _multi("alternative", _part("plain", "Words"), _part("html", "No", "a.html")),
                FOOTER,
            ),
            "Words -- List",
        ),
        (
            _multi(
                "mixed",
                _multi("alternative", _part("plain", "1"), _part("html", "One")),
                _multi("alternative", _part("plain", "2"), _multi("related", _part("html", "Two"))),
            ),
            "One Two",
        ),
        # Not two forms: a text, and what a mailing list adds below it.
        (_multi("mixed", _part("plain", "Words"), _part("html", "<p>List")), "Words List"),
        # A head longer than what is read of a body.
        (
            _part("html", "<style>" + "p{}" * 30_000 + "</style><p>After the style"),
            "After the style",
        ),
        (_part("html", "<p>Short" + "<td x='" + "y" * 40_000 + "'>"), "Short"),
        # What a reply quotes stays out, unless there is nothing else.
        (
            _part("html", "<blockquote type=cite>a<blockquote>b</blockquote>c</blockquote>Mine"),
            "Mine",
        ),
        (_part("html", "Mine</blockquote> too<blockquote type='cite'>quoted"), "Mine too"),
        (_part("html", "<blockquote type=cite><textarea>quoted</textarea></blockquote>Me"), "Me"),
        (_part("html", 'Mine<blockquote class="gmail_quote" style="x">quoted'), "Mine"),
        (_part("html", "<blockquote type=cite>Begin forwarded message"), "Begin forwarded message"),
        (_part("plain", "> quoted\nMine"), "Mine"),
        (_part("plain", "> quoted"), "> quoted"),
        (_part("html", "<div>&gt; quoted</div><div>Mine</div>"), "Mine"),
        (_part("html", "Hi<br>&gt; quoted<br>Mine"), "Hi Mine"),
        (
            _multi("alternative", _part("plain", "Mine"), _part("html", "&gt; quoted")),
            "Mine",
        ),
        # A <blockquote> for the looks: a newsletter's, and Gmail's indentation.
        (_part("html", "<blockquote>News</blockquote>Unsubscribe"), "News Unsubscribe"),
        (
            _part(
                "html",
                'Bring <blockquote class="gmail_quote" style="border: none">a hat</blockquote>',
            ),
            "Bring a hat",
        ),
        # The content of a file, unless it is the whole message.
        (_part("plain", "Words", "body.txt"), "Words"),
        (_mail(_part("plain", "SECRET", "a.txt")), ""),
        (
            _mail(_multi("mixed", _part("plain", "See it"), _part("plain", "SECRET", "a.txt"))),
            "See it",
        ),
    ],
)
def test_snippet_begins_as_the_message_does(body: dict, snippet: str) -> None:
    assert service._snippet_text([body]) == snippet


def test_a_snippet_takes_no_more_of_a_message_than_it_needs() -> None:
    assert service.html_to_text("ab<i>" * 9, most=5) == "ababab"
    assert service.html_to_text("ab<i>" * 9, tags=2) == "ababab"
    for hostile in ("ab<!-->" * 300_000, "a\n" * 1_000_000):
        started = time.process_time()
        parts = [_part("html", hostile)] * 40
        assert service._snippet_text([_multi("mixed", *parts)]).startswith("a")
        assert time.process_time() - started < 1.5  # 7 s when all of it was read


@needs_notmuch
def test_snippets_stay_fast_on_a_hostile_message(tmp_path: Path) -> None:
    svc = _service(tmp_path)
    _deliver(svc, _html_only("<" * 200_000, "slow@evil.test"))
    [row] = svc.nm.search_threads("id:slow@evil.test")
    started = time.perf_counter()
    svc.snippets([row["thread"]])
    assert time.perf_counter() - started < 3.0


def test_charset_meta_regex_is_linear() -> None:
    started = time.process_time()
    mime.strip_charset_meta('<meta charset="x"' + " " * 200_000 + "x")
    assert time.process_time() - started < 0.5
    assert mime.strip_charset_meta('a<meta charset="latin1" />b<META CHARSET="x">c') == "abc"


@needs_notmuch
def test_a_600_message_reply_chain_still_opens(tmp_path: Path) -> None:
    svc = _service(tmp_path)
    raws = []
    for i in range(600):
        head = f"From: s@evil.test\r\nTo: me@example.com\r\nSubject: chain\r\nMessage-ID: <c{i}@evil.test>\r\n"
        if i:
            head += f"In-Reply-To: <c{i - 1}@evil.test>\r\nReferences: <c{i - 1}@evil.test>\r\n"
        raws.append((head + "\r\nhello\r\n").encode())
    _deliver(svc, *raws)
    [row] = svc.nm.search_threads("id:c0@evil.test")
    thread = svc.get_thread(row["thread"])
    assert thread is not None and len(thread["messages"]) == 600
    assert svc.snippets([row["thread"]])


@needs_notmuch
def test_deeply_nested_mime_does_not_crash(tmp_path: Path) -> None:
    svc = _service(tmp_path)
    depth = 1200
    body = "".join(
        f'Content-Type: multipart/mixed; boundary="b{i}"\r\n\r\n--b{i}\r\n' for i in range(depth)
    )
    body += "Content-Type: text/plain\r\n\r\nhi\r\n" + "".join(
        f"--b{i}--\r\n" for i in reversed(range(depth))
    )
    head = "From: s@evil.test\r\nTo: me@example.com\r\nSubject: nest\r\nMessage-ID: <nest@evil.test>\r\nMIME-Version: 1.0\r\n"
    _deliver(svc, (head + body).encode())
    message = svc.get_message("nest@evil.test")
    assert message is not None


@needs_notmuch
def test_snippets_read_only_the_newest_message_of_each_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = _service(tmp_path)
    raws = []
    for i in range(5):
        head = (
            f"From: s@x.test\r\nTo: me@example.com\r\nSubject: t\r\nMessage-ID: <t{i}@x.test>\r\n"
            f"Date: Mon, {i + 1} Dec 2026 10:00:00 +0000\r\n"
        )
        if i:
            head += f"In-Reply-To: <t{i - 1}@x.test>\r\nReferences: <t{i - 1}@x.test>\r\n"
        raws.append((head + f"\r\nmessage number {i}\r\n").encode())
    _deliver(svc, *raws)
    [row] = svc.nm.search_threads("id:t0@x.test")
    shown: list[str] = []
    real = svc.nm.json

    def spy(*args: str, **kw: object) -> object:
        if args[0] == "show":
            shown.append(args[-1])
        return real(*args, **kw)

    monkeypatch.setattr(svc.nm, "json", spy)
    assert svc.snippets([row["thread"]]) == {row["thread"]: "message number 4"}
    assert len(shown) == 1 and "t4@x.test" in shown[0] and "t0@x.test" not in shown[0]


def test_json_nested_beyond_the_bound_is_an_error_not_a_crash() -> None:
    import sys

    from metomail import notmuch
    from metomail.notmuch import NotmuchError

    limit = sys.getrecursionlimit()
    text = "[" * 50_000 + "]" * 50_000
    with contextlib.suppress(NotmuchError):  # decoded, or refused: never a crash
        notmuch._loads_deep(text, "show")
    assert sys.getrecursionlimit() == limit
