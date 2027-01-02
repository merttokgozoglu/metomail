"""The ids notmuch stores, and what it says of a thread's authors: measured here
against the notmuch that is installed, as metomail works them out itself."""

from __future__ import annotations

import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from metomail import mcp
from metomail.actions import Actions
from metomail.api.mail import apply_action
from metomail.notmuch import RENAMED, id_of_file, ids_query, message_id_in, stored_id
from metomail.query import Translation
from tests.test_hostile_mail import _deliver, _service, needs_notmuch

pytestmark = needs_notmuch

AT = b"@mail.test"
HEADERS = {
    "plain": b"Message-ID: <plain@x>",
    "none": b"X-Other: 1",
    "empty": b"Message-ID:",
    "bare": b"Message-ID: bare@x",
    "folded": b"Message-ID:\r\n <folded@x>",
    "189 bytes": b"Message-ID: <" + b"k" * 179 + AT + b">",
    "190 bytes": b"Message-ID: <" + b"k" * 180 + AT + b">",
    "long, in two lines": b"Message-ID: <" + b"k" * 100 + b"\r\n " + b"l" * 100 + AT + b">",
    "long, unclosed": b"Message-ID: <" + b"k" * 200 + AT,
    "long, bare": b"Message-ID: " + b"b" * 200 + AT,
    "very long": b"Message-ID: <" + b"k" * 900 + AT + b">",
    "8-bit": b"Message-ID: <caf\xe9@x>",
    "8-bit, 189 bytes, one more in UTF-8": b"Message-ID: <\xe9" + b"k" * 178 + AT + b">",
    "UTF-8": "Message-ID: <\u0131\u015f\u0131k@x>".encode(),
    "UTF-8, 190 bytes": "Message-ID: <\u0131".encode() + b"k" * 178 + AT + b">",
    "after a broken line": b"References: <a@b\r\nc>\r\nMessage-ID: <after@x>",
    "a NUL in it": b"Message-ID: <nul\0@x>",
    "after some text": b'Message-ID: some "text" <text@x>',
    "after a comment": b"Message-ID: (a (nested\\)) <\\> comment) <(c)n@x>",
    "a blank before the colon": b"Message-ID : <colon@x>",
    "nothing in it": b"Message-ID: <>",
    "one letter": b"Message-ID: <1>",
    "two letters": b"Message-ID: <12>",
    "two blanks in it": b"Message-ID: <two  blanks\t@x>",
    "400 blanks in it": b"Message-ID: <plain@x" + b" " * 400 + b">",
    "blanks in a bare one": b"Message-ID: bare,  two\tblanks",
    "an encoded word": b"Message-ID: =?us-ascii?Q?=3Cencoded=40x=3E?=",
    "an encoded word of a language": b"Message-ID: <a=?utf-8?B?xZ8=?=@x>",
    "no encoded word": b"Message-ID: =?nonsense?Q?x?= <y@x>",
    "words of no known charset": b"Message-ID: <=?unknown-8bit?q?a=E9?=.=?x-none?b?xZ8=?=@x>",
    "bytes that are none of a charset": b"Message-ID: <a=?utf-8?q?=E9=F0=9F=00?=@x>",
    "a character in two words": b"Message-ID: <=?utf-8?q?=C5?= =?UTF-8?Q?=9F?=@x>",
    "words that are not encoded": b"Message-ID: <=?a?z?b?==?*en?q?c?==??q?d?==?a?q?e@x>",
    "words that only look encoded": b"Message-ID: \xc5\x9f=?\xe9=?utf-8?q?a?= =?=?utf-8?q?b?=@x",
    "a blank in an encoded word": b"Message-ID: =?utf-8?q?a_b?=@x",
    "a NUL of no known charset": b"Message-ID: <a=?x-none?q?b=00c?=@x>",
    "a charset only Python has": b"Message-ID: <a=?unicode-escape?q?=5Cu0062?=@x>",
    "a comment after a vertical tab": b"Message-ID: \x0b(<a>) <vt@x>",
    "base64 in pieces": b"Message-ID: <=?utf-8?b?YW Jj?=.=?utf-8?b?YWJjZA?=@x>",
    "encoded words, over 1000 letters": b"Message-ID:"
    + b"\r\n =?us-ascii?Q?=3Cabcdefghijklmnopqrstuvwxyz?=" * 40,
    "raw letters beside encoded ones": b"Message-ID: \xc5\x9f=?utf-8?q?=C5=9F?=\xe9 \xc5\x9f@x",
    "no blank": b"Message-ID: \x1f\xc2\xa0<\xc2\xa0a\x0b\x85@x>",
    "a blank only at its ends": b"Message-ID: \xc2\xa0bare@x\x0c\t",
    "half a character, written out": rb"Message-ID: <\ud800@x> =?us-ascii?Q?a?=",
    "half a character, encoded": b"Message-ID: <a=?utf-7?Q?+2AA-?=@x>",
    "a NUL in an encoded word": b"Message-ID: =?a\0b?Q?x?= <y@x>",
    "carriage returns in it": b"Message-ID: \r<ca\rrriage@x\r>",
    "twice": b"Message-ID: <one@x>\r\nMessage-ID: <two@x>",
}


def _message(header: bytes, subject: str, more: str = "", hour: int = 10) -> bytes:
    date = f"Date: Fri, 01 Jan 2027 {hour}:00:00 +0000\r\n"
    return header + f"\r\nSubject: {subject}\r\n{more}{date}\r\nbody\r\n".encode()


@pytest.mark.parametrize("kind", list(HEADERS))
def test_id_of_file_is_the_id_notmuch_stored(tmp_path: Path, kind: str) -> None:
    svc = _service(tmp_path)
    _deliver(svc, _message(HEADERS[kind], "s"))
    [path] = svc.nm.search_files("*")
    assert svc.nm.search_messages("*") == [id_of_file(path)]
    assert svc.nm.search_files(f"mid:/^{RENAMED}/") == (
        [path] if str(id_of_file(path)).startswith(RENAMED) else []
    )


@pytest.mark.parametrize("end", [b"0A", b"0D"])
def test_an_id_that_cannot_be_looked_for_stops_nothing(tmp_path: Path, end: bytes) -> None:
    odd = b"Message-ID: =?us-ascii?Q?=3Ca=" + end + b"b@x=3E?="
    svc = _service(tmp_path)
    _deliver(svc, _message(odd, "odd", hour=11), _message(HEADERS["plain"], "good"))
    ids = svc.nm.search_messages("*")
    assert {id_of_file(path) for path in svc.nm.search_files("*")} == {None, "plain@x"}
    assert len(ids) == 2
    for query in ("larger:1", "in:inbox"):
        for conversation in (True, False):
            rows = svc.list_threads(query, conversation=conversation)["threads"]
            assert "good" in {row["subject"] for row in rows}
    rows = svc.list_threads("in:inbox")["threads"]
    assert set(svc.snippets([row["thread_id"] for row in rows]).values()) == {"body"}
    # What can be done is done for the others, and it is said how many were not.
    actions = Actions(svc)
    result = actions.apply("star", ids, named=ids)
    assert (result.done, result.skipped, result.unnamed) == (1, 0, 1)
    svc.account.topology, svc.account.gmail_labels = "allmail", True
    assert actions.labels(ids, ["work"], []) == 1
    [queued] = [op for op in svc.store.pending_ops("a") if op["op"] == "gmail_labels"]
    assert queued["payload"]["ids"] == ["plain@x"]
    assert svc.nm.search_messages("tag:flagged and tag:work") == ["plain@x"]
    result = actions.apply("star", [m for m in ids if m != "plain@x"])
    assert (result.done, result.unnamed) == (0, 1)
    assert svc.nm.search_messages(ids_query(ids[:1])) == []
    # Also where each message is named, as an API client does.
    done = apply_action(svc, "unstar", [], ids)
    assert (done["messages"], done["skipped"], done["unnamed"]) == (1, 0, 1)
    assert apply_action(svc, "star", [], ["a\nb@x", "a\nb@x"])["unnamed"] == 1
    assert svc.nm.search_messages("tag:flagged") == []
    actions.apply("star", ids)
    assert svc.nm.search_messages("tag:flagged") == ["plain@x"]


def test_an_agent_reads_a_conversation_with_such_an_id_in_it(tmp_path: Path) -> None:
    svc = _service(tmp_path)
    parts = (
        b"Message-ID: =?us-ascii?Q?=3Ca=0Ab@x=3E?=\r\nReferences: <plain@x>\r\n"
        b"From: x@y\r\nMIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary=B\r\n\r\n"
        b"--B\r\nContent-Type: text/plain\r\n\r\nodd\r\n"
        b"--B\r\nContent-Type: application/pdf\r\n"
        b"Content-Disposition: attachment; filename=a.pdf\r\n\r\nx\r\n--B--\r\n"
    )
    _deliver(svc, _message(HEADERS["plain"], "good"), parts)
    ctx = MagicMock()
    ctx.accounts.all.return_value = [svc.account]
    ctx.service.return_value = svc
    [row] = svc.list_threads("*")["threads"]
    read = mcp._read(ctx, MagicMock(), {"thread_id": row["thread_id"]})
    assert {m["body"].strip() for m in read["messages"]} == {"body", "odd"}
    done = mcp._update(ctx, MagicMock(), {"thread_ids": [row["thread_id"]], "action": "star"})
    assert (done["messages"], done["skipped"]) == (1, 1)
    labels = {"thread_ids": [row["thread_id"]], "add": ["work"]}
    assert mcp._apply_labels(ctx, MagicMock(), labels)["messages"] == 1


@pytest.mark.parametrize(
    "hostile",
    [
        b"=?a?q?x",
        b"=?a?q?x?=",
        b"=?a?q?x?==?b?q?y?=",
        b"=?",
        b"=?aa",
        b"=?punycode?q?" + b"b" * 270_000 + b"?=",
        b"\xe9 ",
    ],
)
def test_a_long_message_id_header_is_read_at_once(hostile: bytes) -> None:
    started = time.process_time()
    assert message_id_in(b"Message-ID: " + hostile * (280_000 // len(hostile) or 1))
    assert time.process_time() - started < 0.5  # 31 s before, holding the interpreter's lock


def test_a_file_that_is_gone_has_no_id(tmp_path: Path) -> None:
    assert id_of_file(tmp_path / "gone") is None


def test_a_search_by_size_lists_messages_with_odd_ids(tmp_path: Path) -> None:
    svc = _service(tmp_path)
    for n, header in enumerate(HEADERS.values()):
        _deliver(svc, _message(header, f"s{n}"))
    result = svc.list_threads("larger:1")
    assert result["total"] == len(result["threads"]) == len(HEADERS)


@pytest.mark.parametrize(
    ("query", "authors"),
    [
        ("*", "Shop | News, Ann, Bo| By"),  # all match: every "|" is from a name
        ("from:shop@x", "Shop | News, Ann, Bo| By"),
        ("from:ann@x", "Ann, Shop | News, Bo| By"),
    ],
)
def test_a_bar_in_a_name_stays(tmp_path: Path, query: str, authors: str) -> None:
    svc = _service(tmp_path)
    _deliver(
        svc,
        _message(b"Message-ID: <1@x>", "s", 'From: "Shop | News" <shop@x>\r\n'),
        _message(b"Message-ID: <2@x>", "s", "From: Ann <ann@x>\r\nReferences: <1@x>\r\n", 11),
        _message(b"Message-ID: <3@x>", "s", 'From: "Bo| By" <bo@x>\r\nReferences: <1@x>\r\n', 12),
    )
    [row] = svc.nm.search_threads(query)
    assert svc._thread_row(row, Translation("*"))["authors"] == authors


def test_stored_id_leaves_what_it_made() -> None:
    once = stored_id("k" * 300)
    assert once.startswith(RENAMED) and stored_id(once) == once
