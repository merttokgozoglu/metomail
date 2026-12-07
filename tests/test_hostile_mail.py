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


@pytest.mark.parametrize("hostile", ["<" * 200_000, "<style>" * 30_000, "<a<b" * 50_000])
def test_html_to_text_is_linear(hostile: str) -> None:
    started = time.perf_counter()
    service.html_to_text(hostile)
    assert time.perf_counter() - started < 1.0  # quadratic took 16 s on 200 KB


def test_html_to_text_keeps_only_visible_text() -> None:
    markup = (
        "<p>Hello&nbsp;<b>world</b></p><STYLE type=x>p{}</style >"
        "<script>alert(1)</script>after<style>never closed"
    )
    assert " ".join(service.html_to_text(markup).split()) == "Hello world after"


@needs_notmuch
def test_snippets_stay_fast_on_a_hostile_message(tmp_path: Path) -> None:
    svc = _service(tmp_path)
    _deliver(svc, _html_only("<" * 200_000, "slow@evil.test"))
    [row] = svc.nm.search_threads("id:slow@evil.test")
    started = time.perf_counter()
    svc.snippets([row["thread"]])
    assert time.perf_counter() - started < 3.0


def test_charset_meta_regex_is_linear() -> None:
    started = time.perf_counter()
    mime.strip_charset_meta('<meta charset="x"' + " " * 200_000 + "x")
    assert time.perf_counter() - started < 0.5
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
