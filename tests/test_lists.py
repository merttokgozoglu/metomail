"""The list of a large folder, kept from what the server says has changed."""

from __future__ import annotations

import imaplib
import random
import time
from pathlib import Path

import pytest

from metomail import lists
from metomail.lists import Book, Known, NotNow, Unable, pack, prepare, unpack


class Server:
    """A mailbox that answers as imaplib does; ``mail`` is uid: (flags, modseq)."""

    def __init__(self, mail: dict[int, tuple[str, int]], *offers: str):
        self.mail, self.validity = mail, 7
        self.capabilities = ("IMAP4REV1", *(offers or ("CONDSTORE", "ENABLE")))
        self.asked: list[str] = []
        self.says: dict[str, list[bytes | None]] = {}
        self.refuses: Exception | str = ""
        self.hides: set[int] = set()  # changes it numbers, and does not show yet

    @property
    def modseq(self) -> int:
        return max((m for _, m in self.mail.values()), default=1)

    def enable(self, what: str) -> None:
        self.asked.append(f"ENABLE {what}")

    def status(self, box: str, what: str) -> None:
        self.asked.append(f"STATUS {box} {what}")

    def select(self, box: str, readonly: bool) -> tuple[str, list[bytes | None]]:
        assert readonly
        self.says = {
            "UIDVALIDITY": [b"%d" % self.validity],
            "HIGHESTMODSEQ": [b"%d" % self.modseq],
        }
        return "OK", [b"%d" % len(self.mail)]

    def response(self, name: str) -> tuple[str, list[bytes | None]]:
        return name, self.says.pop(name, [None])

    def uid(self, command: str, uids: str, items: str) -> tuple[str, list[bytes | None]]:
        assert (command, uids) == ("FETCH", "1:*")
        self.asked.append(items)
        if isinstance(self.refuses, Exception):
            raise self.refuses
        if self.refuses:
            return self.refuses, [None]
        since = int(items.rpartition(" ")[2].rstrip(")"))
        return "OK", [
            b"%d (UID %d MODSEQ (%d) FLAGS (%s \\Recent))" % (n, uid, modseq, flags.encode())
            for n, (uid, (flags, modseq)) in enumerate(sorted(self.mail.items()), 1)
            if modseq > since and uid not in self.hides
        ] or [None]


@pytest.fixture
def book(tmp_path: Path) -> Book:
    return Book(tmp_path / "lists", "me", "All Mail")


def known(server: Server, **other: object) -> Known:
    flags = {uid: lists.clean(flags) for uid, (flags, _) in server.mail.items()}
    k = Known(server.validity, time.time(), [(time.time(), server.modseq)], flags)
    for name, value in other.items():
        setattr(k, name, value)
    return k


def test_a_set_of_uids_survives_packing() -> None:
    roll = random.Random(1)  # noqa: S311
    for _ in range(200):
        uids = sorted(roll.sample(range(1, 60), roll.randint(0, 40)))
        assert list(unpack(pack(uids))) == uids
    assert pack([1, 2, 3, 7, 9, 10]) == "1:3,7,9:10"
    assert list(unpack("3:1")) == [1, 2, 3]  # a server may say it backwards


def test_a_server_cannot_name_endless_numbers() -> None:
    assert list(unpack("3,5:4294967295,77", 7)) == [3, 5, 6, 7, 8, 8]


def test_the_file_gives_back_what_was_put_in(book: Book) -> None:
    flags = {1: "", 2: "\\Seen", 3: "\\Seen", 90: "$Label1 \\Seen"}
    book.known = Known(7, 12.5, [(1.0, 50), (9.5, 55)], flags)
    book.order = lists.Order(7, 55, 99.0, whole=True)
    book.save()
    again = Book(book.path.parent, "me", "All Mail").load()
    assert again.known == book.known
    assert again.order == book.order
    assert list(again.known.flags) == [1, 2, 3, 90]  # type: ignore[union-attr]


@pytest.mark.parametrize(
    "broken",
    ["", "{", "[]", "{}", "null", '{"server": "me", "mailbox": "All Mail", "known": 3}'],
)
def test_a_broken_file_is_as_good_as_none(book: Book, broken: str) -> None:
    book.path.parent.mkdir(parents=True)
    book.path.write_text(broken)
    assert book.load().known is None
    assert book.order is None


def test_a_file_that_lacks_a_message_is_as_good_as_none(book: Book) -> None:
    book.known = Known(7, 12.5, [(1.0, 50)], {1: "", 2: ""})
    book.save()
    book.path.write_text(book.path.read_text().replace("1:2", "1"))
    assert book.load().known is None


def test_a_file_of_another_server_is_as_good_as_none(book: Book) -> None:
    book.known = Known(7, 12.5, [(1.0, 50)], {1: ""})
    book.save()
    assert Book(book.path.parent, "you", "All Mail").load().known is None


def _prepare(server: Server, book: Book) -> str:
    return prepare(server, book)  # type: ignore[arg-type]


def test_flags_follow_the_server_and_what_is_new_comes_with_them(book: Book) -> None:
    server = Server({1: ("\\Seen", 5), 2: ("", 6), 3: ("", 7)})
    book.known = known(server)
    server.mail[1] = ("", 8)
    server.mail[9] = ("\\Flagged", 9)
    del server.mail[3]
    assert _prepare(server, book) == ""
    # Which messages there are is not decided here: 3 is still in it.
    assert book.known.flags == {1: "", 2: "", 3: "", 9: "\\Flagged"}
    assert book.order == lists.Order(7, 9, book.order.at, whole=False)  # type: ignore[union-attr]
    again = Book(book.path.parent, "me", "All Mail").load()
    assert (again.known, again.order) == (book.known, book.order)


@pytest.mark.parametrize("every", [300, 601, 3600])
def test_a_change_that_the_server_shows_late_is_not_missed(
    book: Book, monkeypatch: pytest.MonkeyPatch, every: int
) -> None:
    clock = [10_000.0]
    monkeypatch.setattr(lists.time, "time", lambda: clock[0])
    server = Server({uid: ("", uid) for uid in range(1, 5)})
    book.known = known(server)
    clock[0] += every
    server.mail[2] = ("\\Seen", 10)
    server.hides = {2}
    _prepare(server, book)
    assert book.known.flags[2] == ""
    clock[0] += every
    server.hides = set()
    _prepare(server, book)
    assert book.known.flags[2] == "\\Seen"
    for _ in range(5):
        clock[0] += every
        _prepare(server, book)
    assert server.asked[-1].endswith("(CHANGEDSINCE 10)")
    assert len(book.known.marks) <= 4


def test_without_a_list_the_server_gives_the_whole_one(book: Book) -> None:
    server = Server({1: ("", 5)})
    assert _prepare(server, book) == "the first time"
    assert server.asked == []
    assert book.load().order.whole  # type: ignore[union-attr]


@pytest.mark.parametrize("hours", [25, -1])  # or the clock was wrong
def test_once_a_day_the_server_gives_the_whole_one(book: Book, hours: int) -> None:
    server = Server({1: ("", 5), 2: ("", 6)})
    book.known = known(server, whole_at=time.time() - hours * 3600)
    server.mail[1] = ("\\Seen", 7)
    assert _prepare(server, book) == "once a day"
    # Up to date all the same, or there were nothing to compare it with.
    assert book.known.flags == {1: "\\Seen", 2: ""}
    assert book.load().order.whole  # type: ignore[union-attr]


@pytest.mark.parametrize(
    ("other", "why"),
    [({"uidvalidity": 6}, "made anew"), ({"marks": [(0.0, 3), (1.0, 10**9)]}, "went back")],
)
def test_what_does_not_add_up_is_left_to_the_server(book: Book, other: dict, why: str) -> None:
    server = Server({1: ("", 5)})
    book.known = known(server, **other)
    assert why in _prepare(server, book)
    assert book.known is None
    assert book.load().order.whole  # type: ignore[union-attr]


def test_a_server_that_will_not_say_what_changed_is_left_alone(book: Book) -> None:
    server = Server({1: ("", 5)})
    book.known = known(server)
    server.refuses = "NO"
    with pytest.raises(NotNow):
        _prepare(server, book)
    server.refuses = imaplib.IMAP4.error("BAD")
    with pytest.raises(Unable):
        _prepare(server, book)
    with pytest.raises(Unable):
        _prepare(Server({1: ("", 0)}), book)  # no numbers in this folder


def test_an_order_is_for_one_mbsync(book: Book) -> None:
    """The next one is not to go by it, if nothing was asked for that one."""
    _prepare(Server({1: ("", 5)}), book)
    assert book.order
    at = book.order.at
    for asked, good in ((at - 1, True), (at, True), (at + 0.001, False)):
        again = Book(book.path.parent, "me", "All Mail", asked).load()
        assert (again.order is not None) == good
    assert Book(book.path.parent, "me", "All Mail").load().order


def test_which_servers_can_be_asked() -> None:
    def asked(*offers: str) -> tuple[bool, list[str]]:
        server = Server({1: ("", 5)}, *offers)
        return lists.able(server), server.asked  # type: ignore[arg-type]

    assert asked("CONDSTORE", "ENABLE") == (True, ["ENABLE CONDSTORE"])
    assert asked("CONDSTORE") == (True, [])
    assert asked("XYMHIGHESTMODSEQ", "ENABLE") == (False, [])
    assert asked("CONDSTORE", "ENABLE", "MESSAGELIMIT=1000") == (False, [])


def test_a_server_without_enable_is_asked_for_its_numbers_first(book: Book) -> None:
    server = Server({1: ("", 5)}, "CONDSTORE")
    _prepare(server, book)
    assert server.asked == ['STATUS "All Mail" (HIGHESTMODSEQ)']
