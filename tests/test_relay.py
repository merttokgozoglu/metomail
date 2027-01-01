"""What goes between mbsync and the server, and what is answered from here."""

from __future__ import annotations

import asyncio
import random
import shutil
import socket
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from metomail import relay
from metomail.lists import Book, Known, Order
from metomail.relay import GaveUp, Relay

LIST = b"7 UID FETCH 1:%d (UID FLAGS)\r\n"


@pytest.fixture
def book(tmp_path: Path) -> Book:
    """Messages 1, 2 and 5, as the worker has just left them."""
    out = Book(tmp_path, "me", "All Mail")
    now = time.time()
    out.known = Known(9, now, [(now, 50)], {1: "\\Seen", 2: "", 5: "\\Flagged \\Seen"})
    out.order = Order(9, 50, now, whole=False)
    out.save()
    return out


ROWS = (
    b"* 1 FETCH (UID 1 FLAGS (\\Seen))\r\n"
    b"* 2 FETCH (UID 2 FLAGS ())\r\n"
    b"* 3 FETCH (UID 5 FLAGS (\\Flagged \\Seen))\r\n"
)


class Talk:
    """A relay between an mbsync and a server that say what they are told to."""

    def __init__(self, book: Book, esearch: bool = True):
        self.said: list[str] = []
        self.relay = Relay(lambda box: Book(book.path.parent, "me", box), self.said.append)
        offers = b"* CAPABILITY IMAP4rev1 CONDSTORE%s\r\n" % (b" ESEARCH" if esearch else b"")
        assert self.server(offers) == (offers, b"")

    def mbsync(self, data: bytes) -> tuple[bytes, bytes]:
        """What then goes to mbsync, and what to the server."""
        self.relay.from_mbsync(data)
        return self._take()

    def server(self, data: bytes) -> tuple[bytes, bytes]:
        self.relay.from_server(data)
        return self._take()

    def _take(self) -> tuple[bytes, bytes]:
        out = bytes(self.relay.to_mbsync), bytes(self.relay.to_server)
        self.relay.to_mbsync.clear()
        self.relay.to_server.clear()
        return out

    def open(self, messages: int, uidnext: int, validity: int = 9, box: str = "All Mail") -> None:
        select = b'6 SELECT "%s"\r\n' % box.encode()
        assert self.mbsync(select) == (b"", select)
        answer = (
            b"* FLAGS (\\Seen)\r\n* %d EXISTS\r\n* OK [UIDVALIDITY %d] x\r\n"
            b"* OK [UIDNEXT %d] x\r\n6 OK [READ-WRITE] x\r\n"
        ) % (messages, validity, uidnext)
        assert self.server(answer) == (answer, b"")


SEARCH = b"metomail UID SEARCH RETURN (ALL) UID 1:%d\r\n"


def _there(uids: bytes) -> bytes:
    return b'* ESEARCH (TAG "metomail") UID ALL %s\r\nmetomail OK done\r\n' % uids


def test_mbsync_gets_a_line_for_each_message_there_is(book: Book) -> None:
    talk = Talk(book)
    talk.open(3, 6)
    assert talk.mbsync(LIST % 5) == (b"", SEARCH % 5)
    assert talk.server(_there(b"1:2,5")) == (ROWS + b"7 OK done\r\n", b"")
    # And the next command passes, with its answer.
    assert talk.mbsync(b"8 LOGOUT\r\n") == (b"", b"8 LOGOUT\r\n")
    assert talk.server(b"8 OK bye\r\n") == (b"8 OK bye\r\n", b"")


def test_a_server_without_esearch_is_asked_the_older_way(book: Book) -> None:
    talk = Talk(book, esearch=False)
    talk.open(3, 6)
    assert talk.mbsync(LIST % 5) == (b"", b"metomail UID SEARCH UID 1:5\r\n")
    assert talk.server(b"* SEARCH 5 1\r\n* SEARCH 2\r\nmetomail OK done\r\n")[0].startswith(ROWS)


def test_new_messages_are_asked_for_and_gone_ones_left_out(book: Book) -> None:
    """Numbered as the server does: mbsync goes by it when one goes later."""
    talk = Talk(book)
    talk.open(4, 9)
    talk.mbsync(LIST % 8)
    asked = talk.server(_there(b"1,5,7:8"))
    assert asked == (b"", b"metomail UID FETCH 7:8 (UID FLAGS)\r\n")
    answer = b"* 3 FETCH (UID 7 FLAGS (\\Recent))\r\n* 4 FETCH (FLAGS (\\Seen) UID 8)\r\n"
    assert talk.server(answer) == (b"", b"")
    assert talk.server(b"metomail OK done\r\n") == (
        b"* 1 FETCH (UID 1 FLAGS (\\Seen))\r\n"
        b"* 2 FETCH (UID 5 FLAGS (\\Flagged \\Seen))\r\n"
        b"* 3 FETCH (UID 7 FLAGS ())\r\n"
        b"* 4 FETCH (UID 8 FLAGS (\\Seen))\r\n"
        b"7 OK done\r\n",
        b"",
    )
    talk.relay.close()
    kept = book.load().known
    assert kept is not None
    assert kept.flags == {1: "\\Seen", 5: "\\Flagged \\Seen", 7: "", 8: "\\Seen"}


def test_a_deletion_is_asked_for_again(book: Book) -> None:
    """It may have been undone since, and mbsync makes it final here."""
    book.known.flags.update({1: "\\Deleted \\Seen", 2: "\\DELETED"})  # type: ignore[union-attr]
    book.save()
    talk = Talk(book)
    talk.open(3, 6)
    talk.mbsync(LIST % 5)
    assert talk.server(_there(b"1:2,5")) == (b"", b"metomail UID FETCH 1:2 (UID FLAGS)\r\n")
    told, _ = talk.server(
        b"* 1 FETCH (UID 1 FLAGS (\\Seen))\r\n* 2 FETCH (UID 2 FLAGS (\\Deleted))\r\n"
        b"metomail OK x\r\n"
    )
    assert b"(UID 1 FLAGS (\\Seen))" in told
    assert b"(UID 2 FLAGS (\\Deleted))" in told


def test_many_ranges_are_asked_for_in_parts(book: Book, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(relay, "RANGES", 2)
    talk = Talk(book)
    talk.open(6, 20)
    talk.mbsync(LIST % 19)
    assert talk.server(_there(b"1,2,5,11,13,15"))[1] == b"metomail UID FETCH 11,13 (UID FLAGS)\r\n"
    rows = b"* 4 FETCH (UID 11 FLAGS ())\r\n* 5 FETCH (UID 13 FLAGS ())\r\n"
    assert talk.server(rows + b"metomail OK x\r\n") == (
        b"",
        b"metomail UID FETCH 15 (UID FLAGS)\r\n",
    )
    told, _ = talk.server(b"* 6 FETCH (UID 15 FLAGS ())\r\nmetomail OK x\r\n")
    assert told.count(b"FETCH") == 6


@pytest.mark.parametrize(
    ("said", "why"),
    [
        (_there(b"1:2"), "2 found of 3"),
        (_there(b"1:2,5,9"), "4 found of 3"),
        (_there(b"1:3,5"), "4 found of 3"),
        (_there(b"1,2,9"), "3 found of 3"),
        (_there(b"1:4294967295"), "6 found of 3"),
        (b'* ESEARCH (TAG "metomail") UID\r\nmetomail OK done\r\n', "0 found of 3"),
        (b"metomail NO not now\r\n", "refused"),
        (b"metomail BAD what\r\n", "refused"),
        (b"* 2 EXPUNGE\r\n" + _there(b"1:2,5"), "went meanwhile"),
        (_there(b"1:2,4"), ""),
    ],
)
def test_what_does_not_add_up_is_asked_of_the_server_as_mbsync_did(
    book: Book, said: bytes, why: str
) -> None:
    talk = Talk(book)
    talk.open(3, 6)
    talk.mbsync(LIST % 5)
    told, asked = talk.server(said)
    if not why:  # the server found a message that it then says nothing about
        assert asked == b"metomail UID FETCH 4 (UID FLAGS)\r\n"
        told, asked = talk.server(b"metomail OK done\r\n")
        why = "did not give the flags"
    assert (told, asked) == (b"* 2 EXPUNGE\r\n" if b"EXPUNGE" in said else b"", LIST % 5)
    assert why in talk.said[-1]
    answer = b"* 1 FETCH (UID 1 FLAGS ())\r\n7 OK done\r\n"
    assert talk.server(answer) == (answer, b"")


def test_very_many_gone_or_new_are_left_to_the_server(
    book: Book, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(relay, "MANY_GONE", 1)
    monkeypatch.setattr(relay, "MANY_NEW", 1)
    for uids, messages in ((b"1", 1), (b"1:5", 5)):
        talk = Talk(book)
        talk.open(messages, 6)
        talk.mbsync(LIST % 5)
        assert talk.server(_there(uids)) == (b"", LIST % 5)


def _stale(book: Book) -> None:
    book.order.at -= 3600  # type: ignore[union-attr]


def _tomorrow(book: Book) -> None:
    book.order.at += 3600  # type: ignore[union-attr]


def _no_order(book: Book) -> None:
    book.order = None


@pytest.mark.parametrize("change", [_stale, _tomorrow, _no_order])
def test_without_a_fresh_list_the_server_is_asked_as_ever(
    book: Book, change: Callable[[Book], None]
) -> None:
    change(book)
    book.save()
    talk = Talk(book)
    talk.open(3, 6)
    assert talk.mbsync(LIST % 5) == (b"", LIST % 5)
    assert "not prepared" in talk.said[-1]


def test_a_folder_made_anew_is_asked_for_as_ever(book: Book) -> None:
    talk = Talk(book)
    talk.open(3, 6, validity=10)
    assert talk.mbsync(LIST % 5) == (b"", LIST % 5)


def test_another_folder_is_asked_for_as_ever(book: Book) -> None:
    talk = Talk(book)
    talk.open(3, 6, box="Sent")
    assert talk.mbsync(LIST % 5) == (b"", LIST % 5)


@pytest.mark.parametrize(
    "line",
    [
        LIST % 4,  # mbsync looks for what an interrupted upload left: one of two
        b"7 UID FETCH 1:* (UID FLAGS)\r\n",
        b"7 UID FETCH 3:5 (UID FLAGS)\r\n",
        b"7 UID FETCH 1:5 (UID FLAGS BODY.PEEK[])\r\n",
        b"7 UID STORE 1:5 +FLAGS (\\Seen)\r\n",
    ],
)
def test_other_questions_pass(book: Book, line: bytes) -> None:
    talk = Talk(book)
    talk.open(3, 6)
    assert talk.mbsync(line) == (b"", line)


def test_the_name_of_a_folder_is_the_same_in_utf8(tmp_path: Path) -> None:
    """isync 1.5 on a server with UTF8=ACCEPT, as Gmail is."""
    asked: list[str] = []

    def book(box: str) -> Book:
        asked.append(box)
        return Book(tmp_path, "me", box)

    passing = Relay(book, print)
    passing._messages = 3
    for before, name in (
        (b"", b"[Gmail]/T&APw-m A&-B"),
        (b"5 ENABLE UTF8=ACCEPT\r\n", "[Gmail]/Tüm A&B".encode()),
    ):
        passing.from_mbsync(before + b'6 SELECT "%s"\r\n' % name)
        passing.from_server(b"* 3 EXISTS\r\n* OK [UIDNEXT 6] x\r\n6 OK x\r\n")
        passing.from_mbsync(LIST % 5)
    assert asked == ["[Gmail]/T&APw-m A&-B"] * 2


def test_what_mbsync_sends_meanwhile_waits_its_turn(book: Book) -> None:
    talk = Talk(book)
    talk.open(3, 6)
    assert talk.mbsync(LIST % 5 + b"8 NOOP\r\n9 APPEND x {3+}\r\nab") == (b"", SEARCH % 5)
    assert talk.mbsync(b"c\r\n") == (b"", b"")
    told, asked = talk.server(_there(b"1:2,5"))
    assert told == ROWS + b"7 OK done\r\n"
    assert asked == b"8 NOOP\r\n9 APPEND x {3+}\r\nabc\r\n"


def test_the_whole_list_is_written_down_and_compared(book: Book) -> None:
    book.order.whole = True  # type: ignore[union-attr]
    book.save()
    talk = Talk(book)
    talk.open(3, 8)
    assert talk.mbsync(LIST % 7) == (b"", LIST % 7)
    lines = (
        b"* 1 FETCH (UID 1 FLAGS (\\Seen \\Recent))\r\n"
        b"* 2 FETCH (FLAGS (\\Seen) UID 2)\r\n"
        b"* 3 FETCH (UID 7 FLAGS ())\r\n"
        b"7 OK done\r\n"
    )
    assert talk.server(lines) == (lines, b"")
    talk.relay.close()
    kept = book.load().known
    assert kept is not None
    assert kept.flags == {1: "\\Seen", 2: "\\Seen", 7: ""}
    assert "1 with other flags, 1 new, 1 gone" in talk.said[-1]


@pytest.mark.parametrize(
    "end", [b"7 OK done\r\n", b"7 NO not now\r\n", b"* 1 EXPUNGE\r\n7 OK x\r\n"]
)
def test_a_whole_list_that_is_not_whole_is_not_kept(book: Book, end: bytes) -> None:
    book.order.whole = True  # type: ignore[union-attr]
    before = book.known
    book.save()
    talk = Talk(book)
    talk.open(2 if b"EXPUNGE" in end else 3, 8)
    talk.mbsync(LIST % 7)
    lines = b"* 1 FETCH (UID 1 FLAGS ())\r\n* 2 FETCH (UID 2 FLAGS ())\r\n" + end
    assert talk.server(lines) == (lines, b"")  # the server's own: mbsync's to judge
    talk.relay.close()
    assert book.load().known == before


def test_what_mbsync_changes_is_in_the_list(book: Book) -> None:
    talk = Talk(book)
    talk.open(3, 6)
    talk.mbsync(LIST % 5)
    talk.server(_there(b"1:2,5"))
    talk.mbsync(
        b"11 UID STORE 2,5 +FLAGS.SILENT (\\Answered \\Seen)\r\n"
        b"12 UID STORE 5 -FLAGS.SILENT (\\Flagged)\r\n"
        b"13 UID STORE 1 -FLAGS.SILENT (\\Seen)\r\n"
    )
    talk.server(b"12 OK x\r\n11 OK x\r\n13 NO read-only\r\n")
    talk.mbsync(b'14 SELECT "Sent"\r\n')
    kept = book.load().known
    assert kept is not None
    assert kept.flags == {1: "\\Seen", 2: "\\Answered \\Seen", 5: "\\Answered \\Seen"}


def test_what_is_in_a_message_is_not_an_answer(book: Book) -> None:
    """A body with lines that look like the server's, cut anywhere."""
    body = (
        b"metomail OK done\r\n* 1 EXPUNGE\r\n* 99 EXISTS\r\n7 OK done\r\n"
        b'* ESEARCH (TAG "metomail") UID ALL 1:4\r\n'
    )
    message = b"* 1 FETCH (UID 1 BODY[] {%d}\r\n%s FLAGS ())\r\n" % (len(body), body)
    said = message + b'* 2 FETCH (UID 2 X "{5}" FLAGS (\\Seen))\r\n' + _there(b"1:2,5")
    roll = random.Random(3)  # noqa: S311
    for _ in range(300):
        talk = Talk(book)
        talk.open(3, 6)
        talk.mbsync(LIST % 5)
        cuts = sorted(roll.sample(range(len(said)), roll.randint(0, 12)))
        told = b"".join(
            talk.server(said[a:b])[0] for a, b in zip([0, *cuts], [*cuts, len(said)], strict=True)
        )
        rows = ROWS.replace(b"UID 2 FLAGS ()", b"UID 2 FLAGS (\\Seen)")
        assert told == message + rows + b"7 OK done\r\n"


def test_any_talk_passes_unchanged_wherever_it_is_cut(tmp_path: Path) -> None:
    said = (
        b"* OK [CAPABILITY IMAP4rev1] hi\r\n1 OK in\r\n* LIST () {3}\r\na\nb\r\n"
        b"* 3 FETCH (UID 1 BODY[] {0}\r\n)\r\n* 4 FETCH (BODY[] {12}\r\n{99}\r\nxyz\r\n)\r\n\r\n"
        b"no line feed yet"
    )
    whole = said.rpartition(b"\n")[0] + b"\n"
    roll = random.Random(4)  # noqa: S311
    for _ in range(300):
        passing = Relay(lambda box: Book(tmp_path, "me", box), print)
        cuts = sorted(roll.sample(range(len(said)), roll.randint(0, 12)))
        for a, b in zip([0, *cuts], [*cuts, len(said)], strict=True):
            passing.from_server(said[a:b])
            passing.from_mbsync(said[a:b])
        assert passing.to_mbsync == whole
        assert passing.to_server == whole


def test_they_do_not_agree_to_compress(tmp_path: Path) -> None:
    passing = Relay(lambda box: Book(tmp_path, "me", box), print)
    passing.from_server(b"* CAPABILITY IMAP4rev1 COMPRESS=DEFLATE IDLE\r\n")
    assert passing.to_mbsync == b"* CAPABILITY IMAP4rev1 IDLE\r\n"


def test_a_line_without_an_end_is_given_up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(relay, "LONGEST", 1000)
    passing = Relay(lambda box: Book(tmp_path, "me", box), print)
    with pytest.raises(GaveUp):
        passing.from_server(b"*" * 2000)


# --- the connection -----------------------------------------------------------


@pytest.fixture(scope="module")
def certificate(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    if not shutil.which("openssl"):
        pytest.skip("needs openssl")
    where = tmp_path_factory.mktemp("tls")
    key, cert = where / "key.pem", where / "cert.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
         "-nodes", "-keyout", key, "-out", cert, "-days", "2", "-subj", "/CN=localhost",
         "-addext", "subjectAltName=DNS:localhost"],
        check=True, capture_output=True,
    )  # fmt: skip
    return key, cert


Serve = Callable[[asyncio.StreamReader, asyncio.StreamWriter], "asyncio.Future[None] | object"]


async def _through(serve, security: str, tls=None, say: bytes = b"") -> tuple[bytes, list[str]]:
    """Run the relay against a server; what mbsync would read, until the end."""
    server = await asyncio.start_server(serve, "127.0.0.1", 0, ssl=tls)
    port = server.sockets[0].getsockname()[1]
    ours, theirs = socket.socketpair()
    said: list[str] = []
    running = asyncio.create_task(
        relay.run(
            theirs,
            "localhost",
            port,
            security,
            lambda box: Book(Path("/none"), "me", box),
            said.append,
        )
    )
    reader, writer = await asyncio.open_connection(sock=ours)
    if say:
        writer.write(say)
    try:
        got = await asyncio.wait_for(reader.read(), 10)
        await asyncio.wait_for(running, 10)
        return got, said
    finally:
        writer.close()
        server.close()


def _tls(certificate: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, trusted: bool = True):
    import ssl

    key, cert = certificate
    if trusted:
        monkeypatch.setenv("SSL_CERT_FILE", str(cert))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    return context


async def _greet(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    writer.write(b"* OK hi\r\n")
    assert await reader.readline() == b"1 LOGOUT\r\n"
    writer.write(b"1 OK bye\r\n")
    writer.close()


def test_the_connection_is_encrypted_and_the_certificate_checked(
    certificate: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    tls = _tls(certificate, monkeypatch)
    got, _ = asyncio.run(_through(_greet, "ssl", tls, b"1 LOGOUT\r\n"))
    assert got == b"* OK hi\r\n1 OK bye\r\n"
    monkeypatch.delenv("SSL_CERT_FILE")
    with pytest.raises(GaveUp, match="SSLCertVerificationError"):
        asyncio.run(_through(_greet, "ssl", tls, b""))


def test_starttls_takes_nothing_said_in_the_clear(
    certificate: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    tls = _tls(certificate, monkeypatch)

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(b"* OK [CAPABILITY IMAP4rev1 STARTTLS LOGINDISABLED] hi\r\n")
        assert await reader.readline() == b"metomail STARTTLS\r\n"
        writer.write(b"metomail OK go on\r\n")
        await writer.start_tls(tls)
        assert await reader.readline() == b"1 CAPABILITY\r\n"
        writer.write(b"1 OK done\r\n")
        writer.close()

    got, _ = asyncio.run(_through(serve, "starttls", None, b"1 CAPABILITY\r\n"))
    assert got == b"* OK ready\r\n1 OK done\r\n"

    async def inject(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(b"* OK hi\r\n")
        await reader.readline()
        writer.write(b"metomail OK go on\r\n* OK [CAPABILITY EVIL] hi\r\n")
        await writer.drain()
        writer.close()

    with pytest.raises(GaveUp):
        asyncio.run(_through(inject, "starttls", None, b""))

    async def refuse(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(b"* OK hi\r\n")
        await reader.readline()
        writer.write(b"metomail NO never\r\n")
        await reader.read()
        writer.close()

    with pytest.raises(GaveUp, match="refused STARTTLS"):
        asyncio.run(_through(refuse, "starttls", None, b""))


def test_it_ends_with_mbsync_while_it_still_connects() -> None:
    async def nobody() -> None:
        with socket.socket() as full:  # takes connections, and says nothing
            full.bind(("127.0.0.1", 0))
            full.listen(1)
            ours, theirs = socket.socketpair()
            port = full.getsockname()[1]
            running = asyncio.create_task(
                relay.run(
                    theirs,
                    "localhost",
                    port,
                    "starttls",
                    lambda box: Book(Path("/none"), "me", box),
                    print,
                )
            )
            await asyncio.sleep(0.2)
            assert not running.done()
            ours.close()
            await asyncio.wait_for(running, 3)

    asyncio.run(nobody())


def test_a_server_that_does_not_answer_is_given_up_before_mbsync_gives_up(
    book: Book, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(relay, "PATIENCE", 0.5)

    async def slow(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(b"* OK hi\r\n")
        await reader.readline()
        writer.write(b"* 3 EXISTS\r\n* OK [UIDVALIDITY 9] x\r\n* OK [UIDNEXT 6] x\r\n6 OK x\r\n")
        await reader.read()
        writer.close()

    async def main() -> None:
        server = await asyncio.start_server(slow, "127.0.0.1", 0)
        ours, theirs = socket.socketpair()
        port = server.sockets[0].getsockname()[1]
        running = asyncio.create_task(
            relay.run(
                theirs,
                "localhost",
                port,
                "none",
                lambda box: Book(book.path.parent, "me", box),
                print,
            )
        )
        reader, writer = await asyncio.open_connection(sock=ours)
        writer.write(b'6 SELECT "All Mail"\r\n')
        while not (await reader.readline()).startswith(b"6 "):
            pass
        writer.write(LIST % 5)
        with pytest.raises(GaveUp, match="too long"):
            await asyncio.wait_for(running, 5)
        assert await reader.read() == b"", "no part of a list"
        writer.close()
        server.close()

    asyncio.run(main())


def test_it_does_not_outlive_mbsync_when_the_server_takes_nothing() -> None:
    async def deaf(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(b"* OK hi\r\n")
        writer.transport.pause_reading()  # type: ignore[attr-defined]
        await asyncio.sleep(30)

    async def main() -> None:
        server = await asyncio.start_server(deaf, "127.0.0.1", 0)
        ours, theirs = socket.socketpair()
        port = server.sockets[0].getsockname()[1]
        running = asyncio.create_task(
            relay.run(
                theirs, "localhost", port, "none", lambda box: Book(Path("/none"), "me", box), print
            )
        )
        reader, writer = await asyncio.open_connection(sock=ours)
        await reader.readline()
        for _ in range(400):
            writer.write(b"1 NOOP\r\n" * 10_000)
        before, left = None, 0
        while before != left:  # until nothing moves any more
            before = left
            await asyncio.sleep(0.5)
            left = writer.transport.get_write_buffer_size()
        assert left > 0
        assert not running.done()
        writer.transport.abort()  # mbsync is gone
        await asyncio.wait_for(running, 3)
        server.close()

    asyncio.run(main())


def test_the_whole_list_does_not_end_the_wait_for_late_changes(book: Book) -> None:
    now = time.time()
    book.known.marks = [(now - 900, 30), (now - 300, 40), (now, 50)]  # type: ignore[union-attr]
    book.order.whole = True  # type: ignore[union-attr]
    book.save()
    talk = Talk(book)
    talk.open(3, 6)
    talk.mbsync(LIST % 5)
    talk.server(ROWS + b"7 OK done\r\n")
    talk.relay.close()
    known = book.load().known
    assert known
    assert known.marks == [(now - 900, 30), (now - 300, 40), (now, 50)]
    assert known.whole_at >= now


def test_no_server_is_a_reason_to_give_up() -> None:
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))  # and nobody listens
        ours, theirs = socket.socketpair()
        with ours, pytest.raises(GaveUp, match="ConnectionRefusedError"):
            asyncio.run(
                relay.run(
                    theirs,
                    "localhost",
                    taken.getsockname()[1],
                    "none",
                    lambda box: Book(Path("/none"), "me", box),
                    print,
                )
            )
