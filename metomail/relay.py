"""Between mbsync and the server, to answer its one expensive question.

mbsync starts this program as its ``Tunnel``. Everything passes through as it
is, signing in included, but for one command: the list of every message's UID
and flags, in a folder whose flags lists.py has just brought up to date. That
command waits here while the server is asked, in the same session, which
messages there are. mbsync then gets a line for each of them, numbered as the
server numbers them, and none for any other. It cannot tell the difference, and
all its rules for flags and deletions stay its own.

mbsync removes the local copy of every message that is not in the list. So
whenever something does not add up (the server found more or fewer messages than
the folder has, or one went meanwhile), mbsync's own command goes to the server
after all, and its answer to mbsync.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import select
import socket
import ssl
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from metomail.imap import encode_mutf7
from metomail.lists import GOOD_FOR, Book, Known, clean, pack, parse, unpack

SAYS = "metomail relay: "  # how its lines on standard error begin
STARTED, GAVE_UP, WHOLE = "started", "gave up: ", "the whole list"
CONNECT_TIMEOUT = 20  # seconds for each address
# Seconds for the server to answer the questions from here. mbsync, which hears
# nothing meanwhile, waits 120 (its Timeout).
PATIENCE = 60
CHUNK = 1 << 16
LONGEST = 1 << 26  # bytes of one line
# So many messages gone, or new, at once are left to the server's own list.
MANY_GONE, MANY_NEW = 1000, 20_000
RANGES = 300  # of UIDs in one command
OURS = b"metomail"  # tag of a command from here; mbsync's are numbers

_LITERAL = re.compile(rb"\{(\d{1,18})\+?\}\r?\n$")
_OPEN = re.compile(rb'(\S+) (?:SELECT|EXAMINE) "((?:[^"\\]|\\.)*)"\r?\n', re.IGNORECASE)
_UTF8 = re.compile(rb"\S+ ENABLE UTF8=ACCEPT\r?\n", re.IGNORECASE)
_LIST = re.compile(rb"(\S+) UID FETCH 1:(\d+) \(UID FLAGS\)\r?\n", re.IGNORECASE)
_STORE = re.compile(
    rb"(\S+) UID STORE ([\d:,]+) ([+-])FLAGS(?:\.SILENT)? \(([^()]*)\)\r?\n", re.IGNORECASE
)
_EXISTS = re.compile(rb"\* (\d+) EXISTS\r?\n", re.IGNORECASE)
_EXPUNGE = re.compile(rb"\* \d+ EXPUNGE\r?\n", re.IGNORECASE)
_VALIDITY = re.compile(rb"\* OK \[UIDVALIDITY (\d+)\]", re.IGNORECASE)
_UIDNEXT = re.compile(rb"\* OK \[UIDNEXT (\d+)\]", re.IGNORECASE)
_FETCH = re.compile(rb"\* \d+ FETCH \(", re.IGNORECASE)
_SEARCH = re.compile(rb"\* SEARCH((?: \d+)*) ?\r?\n", re.IGNORECASE)
_ESEARCH = re.compile(rb"\* ESEARCH\b", re.IGNORECASE)
_ALL = re.compile(rb" ALL ([\d:,]+)", re.IGNORECASE)
_OK = re.compile(rb"\S+ OK\b", re.IGNORECASE)
_COMPRESS = re.compile(rb" COMPRESS=DEFLATE\b", re.IGNORECASE)
_OFFERS_ESEARCH = re.compile(rb"\bCAPABILITY\b.* ESEARCH\b", re.IGNORECASE)


class GaveUp(Exception):
    """metomail has to sync without this program."""


class Cutter:
    """Cuts one direction of an IMAP connection into lines and literals."""

    def __init__(self) -> None:
        self._rest = b""
        self._literal = 0
        self._between = True  # the last response or command is complete

    def feed(self, data: bytes) -> Iterator[tuple[bytes, bool]]:
        """Pieces in order, each with whether it is a whole response or command
        of one line. The end of ``data`` waits if its line goes on."""
        data = self._rest + data
        at, size = 0, len(data)
        while at < size:
            if self._literal:
                piece = data[at : at + self._literal]
                self._literal -= len(piece)
                at += len(piece)
                yield piece, False
                continue
            end = data.find(b"\n", at) + 1
            if not end:
                break
            line, at = data[at:end], end
            literal = _LITERAL.search(line, max(0, len(line) - 32)) if line[-3:-2] == b"}" else None
            alone = self._between and literal is None
            self._between = literal is None
            self._literal = int(literal[1]) if literal else 0
            yield line, alone
        self._rest = data[at:]
        if len(self._rest) > LONGEST:
            raise GaveUp("a line without an end")


@dataclass
class Held:
    """mbsync's question for a folder's list, while the answer is made here."""

    line: bytes
    tag: bytes
    upto: int
    book: Book
    known: Known
    there: set[int] | None = None  # the messages, once the server has said
    found: set[int] = field(default_factory=set)
    flags: dict[int, str] = field(default_factory=dict)  # said meanwhile
    to_ask: list[str] = field(default_factory=list)  # UIDs of unknown flags
    later: list[tuple[bytes, bool]] = field(default_factory=list)  # from mbsync, after it


@dataclass
class Noted:
    """The server's own list on its way to mbsync, to be kept."""

    tag: bytes
    upto: int
    book: Book
    flags: dict[int, str] = field(default_factory=dict)


class Relay:
    """What to pass on, and what to answer: ``from_mbsync`` and ``from_server``
    take what came, ``to_mbsync`` and ``to_server`` are what has to go.
    ``book`` gives the file of a folder by its name on the server."""

    def __init__(self, book: Callable[[str], Book], say: Callable[[str], None]):
        self._book, self._say = book, say
        self._commands, self._responses = Cutter(), Cutter()
        self.to_server, self.to_mbsync = bytearray(), bytearray()
        self._utf8 = self._esearch = self._selected = False
        self._opening: bytes | None = None  # tag of a SELECT without its answer
        self._mailbox = ""
        self._messages = self._validity = self._uidnext = 0
        self._expunged = False  # a message went since the folder was opened
        self._held: Held | None = None
        self.held_since: float | None = None
        self._noted: Noted | None = None
        # The open folder's list, kept right while mbsync changes flags.
        self._current: Book | None = None
        self._changed = False
        self._stores: dict[bytes, tuple[str, bytes, set[str]]] = {}

    # --- from mbsync ----------------------------------------------------------

    def from_mbsync(self, data: bytes) -> None:
        for piece, alone in self._commands.feed(data):
            if self._held:
                self._held.later.append((piece, alone))
            else:
                self._command(piece, alone)

    def _command(self, line: bytes, alone: bool) -> None:
        if not alone:
            pass
        elif found := _OPEN.fullmatch(line):
            self.close()
            self._selected, self._opening = True, found[1]
            name = re.sub(rb"\\(.)", rb"\1", found[2]).decode("utf-8", "surrogateescape")
            self._mailbox = encode_mutf7(name) if self._utf8 else name
            self._messages = self._validity = self._uidnext = 0
            self._expunged = False
        elif _UTF8.fullmatch(line):
            self._utf8 = True
        elif found := _LIST.fullmatch(line):
            # One that ends earlier is the first of two (mbsync looks for what
            # an interrupted upload left): not the whole list.
            if (
                self._opening is None
                and self._noted is None
                and int(found[2]) == self._uidnext - 1
                and self._question(line, found[1], int(found[2]))
            ):
                return
        elif found := _STORE.fullmatch(line):
            self._stores[found[1]] = (
                found[2].decode(),
                found[3],
                set(clean(found[4].decode("ascii", "replace")).split()),
            )
        self.to_server += line

    def _question(self, line: bytes, tag: bytes, upto: int) -> bool:
        """mbsync wants the list of the open folder. Whether it is answered here."""
        book = self._book(self._mailbox).load()
        order, known = book.order, book.known
        if (
            order is None
            or order.uidvalidity != self._validity
            or not 0 <= time.time() - order.at < GOOD_FOR
        ):
            if known:
                self._say(f"{self._mailbox}: {WHOLE}: not prepared for it")
            return False
        if order.whole or known is None or known.uidvalidity != self._validity or self._expunged:
            self._noted = Noted(tag, upto, book)
            return False
        self._held = Held(line, tag, upto, book, known)
        self.held_since = time.monotonic()
        how = b"RETURN (ALL) " if self._esearch else b""
        self.to_server += b"%s UID SEARCH %sUID 1:%d\r\n" % (OURS, how, upto)
        return True

    # --- from the server ------------------------------------------------------

    def from_server(self, data: bytes) -> None:
        for piece, alone in self._responses.feed(data):
            if not alone:
                self.to_mbsync += piece
            elif self._held:
                if not self._heard(self._held, piece):
                    self.to_mbsync += piece
            else:
                self.to_mbsync += self._response(piece)

    def _response(self, line: bytes) -> bytes:
        if self._noted and _FETCH.match(line):
            if (row := parse(line)) and row[0] <= self._noted.upto:
                self._noted.flags[row[0]] = row[1]
        elif not self._selected:
            self._esearch = self._esearch or bool(_OFFERS_ESEARCH.search(line))
            # It could not read on if the two agreed to compress.
            return _COMPRESS.sub(b"", line)
        elif _EXPUNGE.fullmatch(line):
            self._expunged = True
        elif self._opening is not None:
            if found := _EXISTS.fullmatch(line):
                self._messages = int(found[1])
            elif found := _VALIDITY.match(line):
                self._validity = int(found[1])
            elif found := _UIDNEXT.match(line):
                self._uidnext = int(found[1])
            elif line.startswith(self._opening + b" "):
                self._opening = None
        elif self._noted and line.startswith(self._noted.tag + b" "):
            noted, self._noted = self._noted, None
            if _good(line):
                self._keep(noted)
        elif (store := self._stores.pop(line.split(b" ", 1)[0], None)) and _good(line):
            self._stored(*store)
        return line

    def _heard(self, held: Held, line: bytes) -> bool:
        """Take what the server says while mbsync's question waits. False if it
        is for mbsync."""
        if line.startswith(OURS + b" "):
            self._answered(held, _good(line))
        elif _FETCH.match(line):
            if row := parse(line):
                held.flags[row[0]] = row[1]
        elif found := _SEARCH.fullmatch(line):
            held.found.update(map(int, found[1].split()))
        elif _ESEARCH.match(line):
            if found := _ALL.search(line):
                held.found.update(unpack(found[1].decode(), held.upto))
        else:
            if _EXPUNGE.fullmatch(line):
                self._expunged = True
            return False
        return True

    def _answered(self, held: Held, good: bool) -> None:
        """One of the commands from here is done."""
        known = held.known.flags
        if not good:
            return self._let_go(held, "the server refused to say what is in it")
        if self._expunged:
            return self._let_go(held, "a message went meanwhile")
        if held.there is None:
            held.there = held.found
            if len(held.there) != self._messages or max(held.there, default=0) > held.upto:
                return self._let_go(held, f"{len(held.there)} found of {self._messages} messages")
            unknown = held.there - known.keys()
            gone = len(known) + len(unknown) - len(held.there)
            if gone > MANY_GONE or len(unknown) > MANY_NEW:
                return self._let_go(held, f"{gone} messages gone and {len(unknown)} new")
            # Undeleted in another client since the worker asked, a message would
            # lose its local copy for good: nothing else a flag does is final.
            unknown |= {
                uid for uid in held.there & known.keys() if "\\deleted" in known[uid].lower()
            }
            ranges = pack(sorted(unknown)).split(",") if unknown else []
            held.to_ask = [",".join(ranges[i : i + RANGES]) for i in range(0, len(ranges), RANGES)]
        if held.to_ask:
            uids = held.to_ask.pop(0).encode()
            self.to_server += b"%s UID FETCH %s (UID FLAGS)\r\n" % (OURS, uids)
            return None
        flags = {**known, **held.flags}
        if not held.there <= flags.keys():
            return self._let_go(held, "the server did not give the flags of all messages")
        known = held.known.flags = {uid: flags[uid] for uid in sorted(held.there)}
        self.to_mbsync += b"".join(
            b"* %d FETCH (UID %d FLAGS (%s))\r\n" % (n, uid, text.encode("ascii", "replace"))
            for n, (uid, text) in enumerate(known.items(), 1)
        )
        self.to_mbsync += held.tag + b" OK done\r\n"
        self._say(f"{self._mailbox}: answered for {len(known)} messages")
        self._current, self._changed = held.book, True
        self._go_on(held)

    def _let_go(self, held: Held, why: str) -> None:
        """mbsync's question goes to the server after all."""
        self._say(f"{self._mailbox}: {WHOLE}: {why}")
        self._noted = Noted(held.tag, held.upto, held.book)
        self.to_server += held.line
        self._go_on(held)

    def _go_on(self, held: Held) -> None:
        self._held = self.held_since = None
        for n, (piece, alone) in enumerate(held.later):
            if self._held:
                self._held.later += held.later[n:]
                break
            self._command(piece, alone)

    def _keep(self, noted: Noted) -> None:
        """The server's list has gone to mbsync whole. It is what the next ones
        are made from."""
        book, here, order = noted.book, noted.flags, noted.book.order
        if order is None or self._expunged or len(here) != self._messages:
            return
        if old := book.known:
            both = here.keys() & old.flags.keys()
            other = sum(here[uid] != old.flags[uid] for uid in both)
            self._say(
                f"{self._mailbox}: compared with the whole list of {len(here)}: {other} with "
                f"other flags, {len(here) - len(both)} new, {len(old.flags) - len(both)} gone"
            )
        flags = dict(sorted(here.items()))
        # With the earlier marks: what the server shows late can be missing in
        # its whole list too.
        marks = old.marks if old else [(order.at, order.modseq)]
        book.known = Known(order.uidvalidity, time.time(), marks, flags)
        self._current, self._changed = book, True

    def _stored(self, uids: str, how: bytes, names: set[str]) -> None:
        """The server took a change of flags from mbsync. Without it in the list
        a message read here could turn unread again, until the server tells."""
        if not (self._current and self._current.known):
            return
        flags = self._current.known.flags
        for uid in unpack(uids, max(flags, default=0)):
            if uid in flags:
                has = set(flags[uid].split())
                flags[uid] = clean(" ".join(has | names if how == b"+" else has - names))
                self._changed = True

    def close(self) -> None:
        """Nothing more comes for the open folder."""
        book, self._current = self._current, None
        self._held = self.held_since = self._noted = None
        self._stores.clear()
        if book and self._changed:
            self._changed = False
            try:
                book.save()
            except OSError as exc:
                self._say(f"{self._mailbox}: its list cannot be kept: {exc}")


def _good(line: bytes) -> bool:
    return bool(_OK.match(line))


# --- the connection -----------------------------------------------------------


async def _line(sock: socket.socket) -> bytes:
    """One line, and not a byte more: what follows STARTTLS's answer in the
    clear must not pass for something the server said under encryption."""
    line = b""
    while not line.endswith(b"\n"):
        byte = await asyncio.get_running_loop().sock_recv(sock, 1)
        if not byte or len(line) > 8192:
            raise GaveUp("the server ended the connection")
        line += byte
    return line


async def _open(host: str, port: int, security: str) -> socket.socket:
    loop = asyncio.get_running_loop()
    error: OSError = OSError(f"{host} has no address")
    for family, kind, proto, _, address in await loop.getaddrinfo(
        host, port, type=socket.SOCK_STREAM
    ):
        sock = socket.socket(family, kind, proto)
        try:
            sock.setblocking(False)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            async with asyncio.timeout(CONNECT_TIMEOUT):
                await loop.sock_connect(sock, address)
                if security == "starttls":
                    await _line(sock)
                    await loop.sock_sendall(sock, b"metomail STARTTLS\r\n")
                    while not (line := await _line(sock)).startswith(b"metomail "):
                        pass
                    if line[9:12].upper() != b"OK ":
                        raise GaveUp("the server refused STARTTLS")
            return sock
        except OSError as exc:  # a timeout too
            error = exc
            sock.close()
        except BaseException:
            sock.close()
            raise
    raise error


async def _connect(
    host: str, port: int, security: str
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    sock = await _open(host, port, security)
    if security == "none":
        return await asyncio.open_connection(sock=sock, limit=CHUNK)
    return await asyncio.open_connection(
        sock=sock,
        limit=CHUNK,
        ssl=ssl.create_default_context(),
        server_hostname=host,
        ssl_handshake_timeout=CONNECT_TIMEOUT,
    )


async def run(
    mbsync: socket.socket,
    host: str,
    port: int,
    security: str,
    book: Callable[[str], Book],
    say: Callable[[str], None],
) -> None:
    """Pass on until one side ends the connection. GaveUp when there is none to
    the server."""
    mbsync_in, mbsync_out = await asyncio.open_connection(sock=mbsync, limit=CHUNK)
    # mbsync says nothing before the server does, but it may be told to end.
    first = asyncio.create_task(mbsync_in.read(CHUNK))
    connecting = asyncio.create_task(_connect(host, port, security))
    await asyncio.wait((first, connecting), return_when=asyncio.FIRST_COMPLETED)
    if first.done() and first.result():
        await asyncio.wait((connecting,))
    if not connecting.done():
        connecting.cancel()
        await asyncio.gather(connecting, return_exceptions=True)
        mbsync_out.close()
        return
    try:
        server_in, server_out = connecting.result()
    except (OSError, GaveUp) as exc:  # with ssl's
        first.cancel()
        mbsync_out.close()
        if isinstance(exc, GaveUp):
            raise
        raise GaveUp(f"{type(exc).__name__}: {exc}") from exc
    relay = Relay(book, say)

    def pass_on() -> None:
        mbsync_out.write(bytes(relay.to_mbsync))
        server_out.write(bytes(relay.to_server))
        relay.to_mbsync.clear()
        relay.to_server.clear()

    if security == "starttls":
        # Its greeting came before the encryption, with what it offered then.
        mbsync_out.write(b"* OK ready\r\n")

    async def up() -> None:
        data = await first
        while data:
            relay.from_mbsync(data)
            pass_on()
            await server_out.drain()
            data = await mbsync_in.read(CHUNK)

    async def down() -> None:
        while data := await server_in.read(CHUNK):
            relay.from_server(data)
            pass_on()
            await mbsync_out.drain()

    async def watch() -> None:
        # While the server takes nothing, nobody reads that mbsync has ended.
        # metomail waits for both.
        ended = select.poll()
        ended.register(mbsync, select.POLLHUP)
        while relay.held_since is None or time.monotonic() - relay.held_since < PATIENCE:
            await asyncio.sleep(1)
            if ended.poll(0):
                return
        raise GaveUp("the server takes too long to say what is in a folder")

    tasks = [asyncio.create_task(task()) for task in (up, down, watch)]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            # A connection that breaks is mbsync's to report, as ever.
            with contextlib.suppress(OSError):
                task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        relay.close()
        server_out.close()
        mbsync_out.close()  # what was written still goes out
        with contextlib.suppress(OSError):
            await mbsync_out.wait_closed()


def main(argv: list[str]) -> int:
    """relay.py <host> <port> <ssl|starttls|none> <directory of lists> <server>
    <time from which on orders are for this mbsync>"""
    host, port, security, directory, server, asked = argv

    def say(text: str) -> None:
        # mbsync may be in the middle of a line.
        sys.stderr.write(f"\n{SAYS}{text}\n")
        sys.stderr.flush()

    def book(mailbox: str) -> Book:
        return Book(Path(directory), server, mailbox, float(asked))

    say(STARTED)
    try:
        asyncio.run(run(socket.socket(fileno=0), host, int(port), security, book, say))
    except GaveUp as exc:
        say(GAVE_UP + str(exc))
        return 1
    except Exception as exc:  # a fault here must not stop an account's sync
        say(f"{GAVE_UP}{type(exc).__name__}: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
