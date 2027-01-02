"""Searching inside attached documents."""

from __future__ import annotations

import os
import shutil
import sqlite3
import threading
import time
import unicodedata
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from metomail import attachments
from metomail.accounts import Account, Accounts, Server
from metomail.attachments import AttachmentReader, AttachmentText, Document
from metomail.maildir import reconcile, write_notmuch_config
from metomail.notmuch import NotmuchError
from metomail.query import translate_query
from metomail.service import AccountService
from metomail.settings import Settings
from metomail.store import Store
from tests import documents as made
from tests.test_extract import pytestmark as reads_documents

needs_notmuch = pytest.mark.skipif(not shutil.which("notmuch"), reason="needs notmuch")
pytestmark = [needs_notmuch, reads_documents]


def _service(tmp_path: Path, account_id: str = "a", **settings: Any) -> AccountService:
    chosen = Settings(data_dir=tmp_path / "data", **settings)
    chosen.ensure_dirs()
    accounts = Accounts(Store(chosen.db_path), chosen)
    account = accounts.save(
        Account(
            id=account_id,
            email=f"{account_id}@example.org",
            imap=Server("imap.example.org", 993, "ssl", "me"),
            roles={"inbox": "INBOX", "trash": "Trash"},
        ),
        imap_password="pw",
    )
    write_notmuch_config(account, accounts)
    return AccountService(account, accounts, accounts.store)


def _deliver(svc: AccountService, mail: dict[str, bytes], folder: str = "INBOX") -> None:
    for sub in ("cur", "new", "tmp"):
        (svc.nm.mail_dir / folder / sub).mkdir(parents=True, exist_ok=True)
    for name, raw in mail.items():
        (svc.nm.mail_dir / folder / "cur" / f"{name}:2,S").write_bytes(raw)
    svc.nm.new()
    reconcile(svc.nm, svc.account, full=True)


def _mail(mid: str, files: dict[str, bytes], **more: Any) -> dict[str, bytes]:
    return {mid: made.message(f"{mid}@x", files, **more).as_bytes()}


@pytest.fixture
def reader() -> Iterator[AttachmentReader]:
    running = AttachmentReader()
    yield running
    running.stop()
    assert running._thread is None or not running._thread.is_alive()


Look = Callable[..., None]


@pytest.fixture
def look(reader: AttachmentReader) -> Look:
    def looking(*services: AccountService, whole: bool = True) -> None:
        for svc in services:
            reader.look(svc, whole)
        with reader._change:
            assert reader._change.wait_for(lambda: not reader._waiting and not reader._now, 60)
        assert not reader.unreadable

    return looking


def _ids(svc: AccountService, query: str) -> list[str]:
    tr = svc.translate(query)
    found = svc.nm.search_messages(tr.query, 0, 100, tr.include_excluded)
    return sorted(mid.removesuffix("@x") for mid in found)


@pytest.fixture
def svc(tmp_path: Path, look: Look) -> AccountService:
    svc = _service(tmp_path)
    _deliver(
        svc,
        {
            **_mail("bill", {"fatura.pdf": made.pdf("Elektrik FATURASI", "IBAN TR12 3456")}),
            **_mail("plan", {"plan.docx": made.docx("The quarterly budgets, invoiced")}),
            **_mail("both", {"a.xlsx": made.xlsx([["budget"]])}, body="our invoice"),
            **_mail("none", {"photo.jpg": b"\xff\xd8"}, body="budget without a file"),
        },
    )
    _deliver(svc, _mail("gone", {"old.pdf": made.pdf("budget of 1999")}), "Trash")
    look(svc)
    return svc


def test_finds_what_is_in_documents(svc: AccountService) -> None:
    assert _ids(svc, "elektrik") == ["bill"]
    assert _ids(svc, "budget") == ["both", "none", "plan"]  # not what is in Trash, as ever
    assert _ids(svc, "budget in:trash") == ["gone"]
    assert _ids(svc, "budget in:anywhere") == ["both", "gone", "none", "plan"]


def test_search_operators_mean_what_they_did(svc: AccountService) -> None:
    assert _ids(svc, "budget -invoice") == ["none"]  # one has it in its text, one in its file
    assert _ids(svc, "budget invoice") == ["both", "plan"]  # in text and file together
    assert _ids(svc, "elektrik OR quarterly") == ["bill", "plan"]
    assert _ids(svc, "{elektrik quarterly} -filename:pdf") == ["plan"]
    assert _ids(svc, "-(elektrik OR quarterly) in:inbox") == ["both", "none"]
    assert _ids(svc, "elektrik after:2027/01/02") == []
    assert _ids(svc, "elektrik from:ada larger:1K") == ["bill"]


def test_words_phrases_and_beginnings(svc: AccountService) -> None:
    assert _ids(svc, "invoices") == ["both", "plan"]  # by their stem
    assert _ids(svc, '"quarterly budgets"') == ["plan"]
    assert _ids(svc, '"quarterly budget"') == []  # a phrase is exact
    assert _ids(svc, "+budgets") == ["plan"]
    assert _ids(svc, "budg*") == ["both", "none", "plan"]
    assert _ids(svc, '"tr12 3456"') == ["bill"]
    assert _ids(svc, "\u201cquarterly budgets\u201d") == ["plan"]  # as phones type them
    assert _ids(svc, "-budget elektrik") == ["bill"]


def test_words_that_are_operators_to_notmuch(tmp_path: Path, look: Look) -> None:
    svc = _service(tmp_path)
    mail = _mail("text", {}, body="a hotel near the airport, a near-term plan")
    mail |= _mail("file", {"a.pdf": made.pdf("hotel near airport xor adj near-term")})
    _deliver(svc, mail)
    look(svc)
    for query in (
        "hotel near airport",
        "near",
        "near-term",
        "airport near, hotel",
        "hotel Near airport",
    ):
        assert _ids(svc, query) == ["file", "text"], query
    assert _ids(svc, "xor adj") == ["file"]


@pytest.mark.parametrize("typed", ["faturası", "FATURASI", "Faturasi", "fatura*", "elektrık"])
def test_turkish_letters_do_not_matter(svc: AccountService, typed: str) -> None:
    assert _ids(svc, typed) == ["bill"]


@pytest.mark.parametrize(
    ("typed", "written"),
    [("lodz", "Łódź"), ("Łódź", "lodz"), ("strasse", "Straße"), ("kobenhavn", "København"),
     ("dakovo", "Đakovo"), ("finance", "ﬁnance"), ("naïve", "naive")],
)  # fmt: skip
def test_letters_with_marks_are_found_without(tmp_path: Path, typed: str, written: str) -> None:
    index = AttachmentText(tmp_path / "a.db")
    index.prepare()
    index.add("m@x", [Document("a.pdf", "text", unicodedata.normalize("NFKC", written))])
    assert index.find(typed) == [("m@x", "a.pdf")]


def _rows(svc: AccountService, query: str, **more: Any) -> list[Any]:
    return [row["found_in"] for row in svc.list_threads(query, **more)["threads"]]


def test_the_list_names_the_document(svc: AccountService) -> None:
    bill = {"names": ["fatura.pdf"], "total": 1, "messages": ["bill@x"]}
    assert _rows(svc, "elektrik") == _rows(svc, "elektrik larger:1K") == [bill]
    assert _rows(svc, "elektrik", conversation=False) == [bill]
    assert _rows(svc, "from:ada") == [None] * 4
    found = [row and row["names"] for row in _rows(svc, "budget")]
    assert sorted(found, key=str) == [None, ["a.xlsx"], ["plan.docx"]]


def test_the_list_says_how_many_documents_there_are(tmp_path: Path, look: Look) -> None:
    svc = _service(tmp_path)
    files = {f"{i:02}.pdf": made.pdf(f"offer {i}") for i in range(12)}
    _deliver(svc, _mail("many", files))
    _deliver(
        svc, {"b": _mail("b", {"x.pdf": made.pdf("nameless")})["b"].replace(b'"x.pdf"', b'""')}
    )
    look(svc)
    (row,) = _rows(svc, "offer")
    assert (len(row["names"]), row["total"], row["messages"]) == (10, 12, ["many@x"])
    (row,) = _rows(svc, "offer 7")  # the one that has both words, and no other
    assert row == {"names": ["07.pdf"], "total": 1, "messages": ["many@x"]}
    (row,) = _rows(svc, "nameless")
    assert row["names"] == ["a document without a name"]


def test_an_action_takes_what_the_list_shows(svc: AccountService) -> None:
    assert svc.message_ids(query="elektrik") == ["bill@x"]
    # And no more: not what is in Trash, nor what is smaller than asked for.
    assert set(svc.message_ids(query="budget")) == {"plan@x", "both@x", "none@x"}
    assert svc.message_ids(query="budget in:trash") == ["gone@x"]
    assert svc.message_ids(query="budget", within="tag:deleted") == ["gone@x"]
    assert svc.message_ids(query="elektrik", message_ids=["gone@x"]) == ["bill@x", "gone@x"]
    for query in ("budget larger:1G", "larger:1G", "has:drive"):
        with pytest.raises(ValueError):
            svc.message_ids(query=query)


@pytest.mark.parametrize(
    "query",
    ['"', '""', "*", "-", "a\x00b", "(", '"*"', "***", "elektrik NEAR faturası", "a ADJ/3 b",
     "\ud800", "x" * 2000, "' OR 1=1 --", "a AND OR NOT"],
)  # fmt: skip
def test_odd_searches_are_no_error(svc: AccountService, query: str) -> None:
    assert svc.documents is not None
    svc.documents.find(query)
    svc.documents.find(query, exact=True)
    if "\ud800" not in query and "\x00" not in query:  # the API refuses those
        svc.list_threads(query)


def test_what_leaves_the_mailbox_leaves_the_index(svc: AccountService, look: Look) -> None:
    assert svc.documents is not None
    os.unlink(svc.nm.mail_dir / "INBOX" / "cur" / "bill:2,S")
    svc.nm.new()
    look(svc)
    assert svc.documents.find("elektrik") == []
    with sqlite3.connect(svc.documents.path) as db:
        rows = {t: f"SELECT count(*) FROM {t}" for t in ("message", "attached", "document")}  # noqa: S608
        # One of the messages has a file that does not say what it is: a picture.
        assert [db.execute(rows[t]).fetchone()[0] for t in rows] == [4, 3, 3]
        for index in ("words", "stems"):
            db.execute(f"CREATE VIRTUAL TABLE temp.v_{index} USING fts5vocab(main, {index}, row)")
            terms = {term for (term,) in db.execute(f"SELECT term FROM v_{index}")}  # noqa: S608
            assert "1999" in terms and not {"elektrik", "iban"} & terms


def test_a_document_that_many_have_is_kept_once(tmp_path: Path, look: Look) -> None:
    svc = _service(tmp_path)
    terms = made.pdf("the same conditions")
    mail = {k: v for i in range(3) for k, v in _mail(f"m{i}", {f"{i}.pdf": terms}).items()}
    _deliver(svc, mail)
    look(svc)
    assert svc.documents is not None
    assert sorted(svc.documents.find("conditions")) == [(f"m{i}@x", f"{i}.pdf") for i in range(3)]
    svc.documents.remove(["m0@x", "m1@x"])
    assert svc.documents.find("conditions") == [("m2@x", "2.pdf")]
    with sqlite3.connect(svc.documents.path) as db:
        assert db.execute("SELECT count(*) FROM document").fetchone() == (1,)


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The files that are read."""
    files: list[str] = []
    real = attachments._Program.read

    def noting(self: attachments._Program, path: Path) -> tuple[str, bytes]:
        files.append(path.name.partition(":")[0])
        return real(self, path)

    monkeypatch.setattr(attachments._Program, "read", noting)
    return files


def test_reads_only_what_is_new(svc: AccountService, look: Look, asked: list[str]) -> None:
    look(svc)
    asked.clear()
    svc.nm.tag("*", add=["seen-again"])  # every message has changed, but not its files
    look(svc)
    assert asked == []
    _deliver(svc, _mail("new", {"new.pdf": made.pdf("fresh")}))
    look(svc)
    assert asked == ["new"]
    assert _ids(svc, "fresh") == ["new"]


def test_reads_the_newest_first(tmp_path: Path, look: Look, asked: list[str]) -> None:
    svc = _service(tmp_path)
    for name, year in (("old", 2019), ("new", 2027), ("middle", 2023)):
        date = f"Fri, 01 Jan {year} 10:00:00 +0000"
        _deliver(svc, _mail(name, {"a.pdf": made.pdf("x")}, date=date))
    look(svc)
    assert asked == ["new", "middle", "old"]


def test_accounts_take_turns(
    tmp_path: Path, look: Look, asked: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(attachments, "TURN", 2)
    first, second = _service(tmp_path), _service(tmp_path, "b")
    for svc in (first, second):
        for i in range(5):
            _deliver(svc, _mail(f"{svc.account.id}{i}", {"a.pdf": made.pdf("x")}))
    look(first, second)
    assert sorted(asked) == [f"{a}{i}" for a in "ab" for i in range(5)]
    assert "".join(name[0] for name in asked) == "aabbaabbab"


def test_mail_that_comes_meanwhile_is_read_next(
    tmp_path: Path, reader: AttachmentReader, look: Look, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reading a large mailbox for the first time can take hours."""
    monkeypatch.setattr(attachments, "TURN", 1)
    svc = _service(tmp_path)
    for i in range(4):
        _deliver(svc, _mail(f"m{i}", {"a.pdf": made.pdf("x")}))
    read: list[str] = []
    real = attachments._Program.read

    def and_mail_comes(self: attachments._Program, path: Path) -> tuple[str, bytes]:
        read.append(path.name.partition(":")[0])
        if len(read) == 1:
            _deliver(svc, _mail("news", {"a.pdf": made.pdf("x")}))
            reader.look(svc, True)
        return real(self, path)

    monkeypatch.setattr(attachments._Program, "read", and_mail_comes)
    look(svc)
    assert read.index("news") == 1
    assert sorted(read) == ["m0", "m1", "m2", "m3", "news"]


def test_a_draft_and_the_mail_it_became(tmp_path: Path, look: Look) -> None:
    """They have one Message-ID, and need not have the same file."""
    svc = _service(tmp_path)
    _deliver(svc, _mail("d", {"offer-1.pdf": made.pdf("alpha")}), "Drafts")
    look(svc)
    assert _ids(svc, "alpha") == ["d"]
    _deliver(svc, _mail("d", {"offer-2.pdf": made.pdf("the second, beta")}), "Sent")
    look(svc)
    assert _ids(svc, "alpha") == _ids(svc, "beta") == ["d"]
    (svc.nm.mail_dir / "Drafts" / "cur" / "d:2,S").unlink()
    svc.nm.new()
    look(svc)
    assert _ids(svc, "alpha") == []
    assert _ids(svc, "beta") == ["d"]


def test_a_copy_without_the_attachment(tmp_path: Path, look: Look) -> None:
    """A mailing list takes them away, and the copy in Sent still has it."""
    svc = _service(tmp_path)
    _deliver(svc, _mail("c", {}, body="The list has removed a file called contract.pdf"))
    _deliver(svc, _mail("c", {"contract.pdf": made.pdf("liability")}), "Sent")
    look(svc)
    assert _ids(svc, "liability") == ["c"]


def test_nothing_is_forgotten_while_the_mailbox_is_indexed_anew(
    svc: AccountService, look: Look, asked: list[str]
) -> None:
    """The index of messages can be lost, and made anew for hours. What was
    read from the documents stays meanwhile."""
    shutil.rmtree(svc.nm.mail_dir / ".notmuch")
    away = svc.nm.mail_dir.parent / "away"
    (svc.nm.mail_dir / "INBOX" / "cur" / "bill:2,S").rename(away)
    svc.nm.new()  # as if it had been ended half-way
    look(svc, whole=False)
    assert svc.documents and svc.documents.find("elektrik")
    away.rename(svc.nm.mail_dir / "INBOX" / "cur" / "bill:2,S")
    svc.nm.new()
    look(svc)
    assert svc.documents.find("elektrik")
    assert asked == []


def test_an_id_that_no_search_can_name(
    tmp_path: Path, look: Look, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One mail of that sort must not have the whole mailbox searched after
    every sync."""
    svc = _service(tmp_path)
    _deliver(svc, _mail("m", {"a.pdf": made.pdf("fine")}))
    odd = _mail("odd", {"a.pdf": made.pdf("x")})["odd"]
    _deliver(svc, {"odd": odd.replace(b"<odd@x>", b"<o=?utf-8?Q?=0A?=dd@x>")})
    look(svc)
    assert _ids(svc, "fine") == ["m"]
    searched: list[str] = []
    real = attachments._messages
    monkeypatch.setattr(
        attachments, "_messages", lambda nm, query: searched.append(query) or real(nm, query)
    )
    look(svc)
    assert searched == []
    _deliver(svc, _mail("more", {"a.pdf": made.pdf("fresh")}))
    look(svc)
    look(svc)
    assert _ids(svc, "fresh") == ["more"]
    assert len(searched) == 1 and "lastmod" in searched[0]
    # Nor does it hide that another one is gone.
    (svc.nm.mail_dir / "INBOX" / "cur" / "m:2,S").unlink()
    svc.nm.new()
    look(svc)
    assert svc.documents and svc.documents.find("fine") == [] and svc.documents.find("fresh")


KINDS = {
    **{e: made.TYPES[".pdf"] for e in ("pdf",)},
    "docx": made.TYPES[".docx"],
    "docm": "application/vnd.ms-word.document.macroEnabled.12",
    "xlsx": made.TYPES[".xlsx"],
    "xlsm": "application/vnd.ms-excel.sheet.macroEnabled.12",
    "pptx": made.TYPES[".pptx"],
    "pptm": "application/vnd.ms-powerpoint.presentation.macroEnabled.12",
    "ppsx": "application/vnd.openxmlformats-officedocument.presentationml.slideshow",
    "odt": made.TYPES[".odt"],
    "ods": "application/vnd.oasis.opendocument.spreadsheet",
    "odp": "application/vnd.oasis.opendocument.presentation",
    "doc": "application/msword",
    "xls": "application/vnd.ms-excel",
    "ppt": "application/vnd.ms-powerpoint",
}


def test_every_kind_is_looked_at(tmp_path: Path, look: Look) -> None:
    """notmuch chooses the messages, by the type or by the name."""
    svc, mail = _service(tmp_path), {}
    for end, kind in KINDS.items():
        pdf = made.pdf("word")
        mail |= _mail(f"{end}-name", {f"My File.{end.upper()}": pdf}, type="application/x-any")
        named = made.message(f"{end}-type@x", {"zz": pdf}, type=kind).as_bytes()
        mail[f"{end}-type"] = named.replace(b' filename="zz"', b"")
    # notmuch keeps no name of what is to be shown in its place.
    for how in (b"inline", b"x-none"):
        shown = made.message(
            f"{how.decode()}@x", {"a.docx": made.docx("word")}, type="application/octet-stream"
        )
        raw = shown.as_bytes().replace(b"Disposition: attachment", b"Disposition: " + how)
        mail[how.decode()] = raw
    _deliver(svc, mail)
    look(svc)
    assert svc.documents is not None
    found = {mid.removesuffix("@x") for mid, _ in svc.documents.find("word")}
    # Excel's old type without a name that says so can be anything, a CSV
    # file for one, and only what begins like a document is read.
    sure = {f"{end}-{how}" for end in KINDS for how in ("name", "type")} | {"inline", "x-none"}
    assert sure - found == {"doc-type", "xls-type", "ppt-type"}


def test_a_file_that_was_renamed_is_read(tmp_path: Path, look: Look) -> None:
    svc = _service(tmp_path)
    _deliver(svc, _mail("m", {"a.pdf": made.pdf("moved")}))
    file = svc.nm.mail_dir / "INBOX" / "cur" / "m:2,S"
    file.rename(file.with_name("m:2,FS"))  # starred on a phone, not indexed yet
    look(svc)
    assert _ids(svc, "moved") == ["m"]


def _some_time_later(svc: AccountService) -> None:
    assert svc.documents
    with sqlite3.connect(svc.documents.path) as db:
        db.execute("UPDATE message SET last = last - ?", (attachments.LATER,))


def test_a_file_that_is_away_is_read_later(tmp_path: Path, look: Look) -> None:
    svc = _service(tmp_path)
    _deliver(svc, _mail("m", {"a.pdf": made.pdf("later")}))
    file = svc.nm.mail_dir / "INBOX" / "cur" / "m:2,S"
    file.rename(tmp_path / "away")
    look(svc)
    assert _ids(svc, "later") == []
    (tmp_path / "away").rename(file)
    _some_time_later(svc)
    look(svc)
    assert _ids(svc, "later") == ["m"]
    # Read, moved to another folder by mbsync, and notmuch does not know yet.
    svc.nm.run("tag", "+x", "--", "id:m@x", check=True)
    file.rename(tmp_path / "away")
    look(svc)
    assert _ids(svc, "later") == ["m"]


def test_a_message_that_is_opened_just_then(
    tmp_path: Path, look: Look, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Marked as read, its file has another name. It had to wait ten minutes."""
    svc = _service(tmp_path)
    _deliver(svc, _mail("m", {"a.pdf": made.pdf("fresh")}))
    file = svc.nm.mail_dir / "INBOX" / "cur" / "m:2,S"
    real = attachments._Program.read

    def read(self: attachments._Program, path: Path) -> tuple[str, bytes]:
        if file.exists():
            file.rename(file.with_name("m:2,FS"))
        return real(self, path)

    monkeypatch.setattr(attachments._Program, "read", read)
    look(svc)
    assert svc.documents and svc.documents.find("fresh") and svc.documents.unsearched() is None


def test_what_was_known_stays_until_something_is_read(
    tmp_path: Path, look: Look, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = _service(tmp_path)
    _deliver(svc, _mail("m", {"a.pdf": made.pdf("first")}))
    look(svc)
    (svc.nm.mail_dir / "INBOX" / "cur" / "m:2,S").unlink()
    mail = _mail("m", {"a.pdf": made.pdf("second"), "b.pdf": made.pdf("more")})
    _deliver(svc, {"sent": mail["m"]})
    monkeypatch.setattr(attachments._Program, "read", lambda self, path: ("killed", b""))
    look(svc)
    assert svc.documents and svc.documents.find("first")
    assert svc.documents.unsearched() == {"left": 1, "total": 1, "stopped": ""}
    monkeypatch.undo()
    _some_time_later(svc)
    look(svc)
    assert svc.documents.find("second") and not svc.documents.find("first")


def test_a_word_in_thousands_of_documents(tmp_path: Path) -> None:
    """The messages are named in the search, which gets too long for an
    argument of a program."""
    svc = _service(tmp_path)
    odd = ["semi;colon@x", "back\\slash@x", "hash#1@x", "per%cent@x", 'quote"q@x', "par(en)@x"]
    odd += ["[br]@x", "$d@x", "\\n@x", "comma,@x"]
    mids = odd + [f"{i:05}.{'y' * 60}@example.org" for i in range(3000)]
    mail = {
        str(i): f"Message-ID: <{mid}>\nFrom: a@x\nSubject: s\n\nbody\n".encode()
        for i, mid in enumerate(mids)
    }
    mail["other"] = b"Message-ID: <other@x>\nFrom: a@x\nSubject: s\n\nbody\n"
    _deliver(svc, mail)
    index = svc.documents
    assert index is not None
    index.prepare()
    with index._db() as db:  # all at once: three thousand commits take long
        document = index._document(db, Document("", "text", "common words"))
        rows = [(mid,) for mid in mids]
        db.executemany("INSERT INTO message (mid, files, tries, last) VALUES (?, '', 0, 0)", rows)
        db.execute("INSERT INTO attached SELECT id, ?, 'a.pdf' FROM message", (document,))
    tr = svc.translate("common")
    assert len(tr.query) > 200_000
    assert set(svc.nm.search_messages(tr.query, 0, 9999)) == set(mids)
    found = svc.list_threads("common", page_size=50)
    assert (len(found["threads"]), found["total"]) == (50, len(mids))
    assert all(row["found_in"]["names"] == ["a.pdf"] for row in found["threads"])
    assert svc.nm.search_messages(svc.translate("-common").query, 0, 9) == ["other@x"]
    assert len(svc.message_ids(query="common")) == len(mids)
    assert svc._counts and all(len(key) < 100 for key in svc._counts)


def test_a_search_does_not_get_too_long_for_notmuch() -> None:
    """Forty words, each in the documents of 6,500 messages, took it 9 s and 330 MB."""
    named = [(f"{i}@x", "a.pdf") for i in range(6500)]
    few = translate_query(" ".join(f"w{i}" for i in range(15)), find=lambda *_: named)
    assert not few.too_common and few.in_documents and len(few.attached) == 6500
    words = " ".join(f"w{i}" for i in range(16))
    many = translate_query(f"-{words}", find=lambda *_: named)
    assert many.too_common and not many.in_documents and not many.attached
    assert many.query == " AND ".join(["(NOT w0)", *words.split()[1:]])
    same = translate_query("common " * 16, find=lambda *_: named)
    assert same.too_common  # the ids are there each time


def test_counts_what_many_documents_have_in_time(
    svc: AccountService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """notmuch counts messages by the minute when thousands are named. That was
    a list in the message view which did not come at all."""
    plain, whole = (svc.list_threads("budget", conversation=c) for c in (False, True))
    counted: list[bool] = []
    real = svc.nm.count

    def count(query: str, threads: bool = False, include_excluded: bool = False) -> int:
        counted.append(threads)
        return real(query, threads, include_excluded)

    monkeypatch.setattr(svc.nm, "count", count)
    monkeypatch.setattr("metomail.service.NAMES_MANY", 10)
    svc.invalidate_counts()
    assert svc.list_threads("budget", conversation=False) == plain
    assert svc.list_threads("budget", conversation=True) == whole
    assert counted == [True]

    def fails(*args: object, **more: object) -> int:
        raise NotmuchError("no answer")

    svc.invalidate_counts()
    monkeypatch.setattr(svc.nm, "count", fails)
    there = svc.list_threads("budget", conversation=True)
    assert there["threads"] == whole["threads"] and there["total_is_exact"] is False


def test_says_when_documents_were_left_out(
    svc: AccountService, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("metomail.query.MAX_NAMED", 1)
    listed = svc.list_threads("budget")
    assert listed["too_common"] is True and not {"unsearched", "looking"} & listed.keys()
    assert [row["thread_id"] for row in listed["threads"]]
    assert "too_common" not in svc.list_threads("elektrik")


def test_damage_that_a_search_finds_is_mended(svc: AccountService, look: Look) -> None:
    """Reading goes on well where only the words are damaged."""
    index = svc.documents
    assert index is not None
    with sqlite3.connect(index.path) as db:
        db.execute("UPDATE stems_data SET block = zeroblob(length(block)) WHERE id > 10")
    mend, index.mend = index.mend, lambda: None
    assert index.find("elektrik") == []
    assert svc.list_threads("elektrik")["unsearched"] == {"left": 0, "total": 0, "stopped": ""}
    index._damaged = False
    index.mend = mend
    assert index.find("elektrik") == []  # which has it mended, also without a sync
    look()
    assert _ids(svc, "elektrik") == ["bill"]
    assert "unsearched" not in svc.list_threads("elektrik")


def test_an_index_that_was_deleted_is_made_again(svc: AccountService, look: Look) -> None:
    assert svc.documents is not None
    for file in svc.documents.path.parent.glob("attachments.db*"):
        file.unlink()
    assert _ids(svc, "elektrik") == []
    look()
    assert _ids(svc, "elektrik") == ["bill"]


def test_a_damaged_text_is_noticed_when_its_mail_goes(svc: AccountService, look: Look) -> None:
    """SQLite has no checksums. It came up again at every look, and nothing was
    removed any more."""
    index = svc.documents
    assert index is not None
    with sqlite3.connect(index.path) as db:
        db.execute("UPDATE document SET text = zeroblob(length(text))")
    (svc.nm.mail_dir / "INBOX" / "cur" / "bill:2,S").unlink()
    svc.nm.new()
    look(svc)
    look(svc)
    assert index.find("elektrik") == []
    assert _ids(svc, "budget") == ["both", "none", "plan"]
    assert index.unsearched() is None


@pytest.mark.parametrize(
    "harm",
    [
        "UPDATE message SET mid = CAST(x'ff41' AS TEXT) WHERE mid = 'bill@x'",
        "UPDATE stems_config SET v = 99 WHERE k = 'version'",
        "UPDATE sqlite_schema SET sql = replace(sql, '-- it was tried', CAST(x'ff' AS TEXT))",
    ],
)
def test_every_sort_of_damage_is_mended(svc: AccountService, look: Look, harm: str) -> None:
    """SQLite says it in several ways. With some of them no document was found or
    read any more, and with the last every search was an error."""
    assert svc.documents is not None
    with sqlite3.connect(svc.documents.path) as db:
        db.execute("PRAGMA writable_schema = ON")
        db.execute(harm)
    _ids(svc, "elektrik")
    look(svc)
    look(svc)
    assert _ids(svc, "elektrik") == ["bill"]


def test_a_mistake_of_ours_is_no_damage(svc: AccountService) -> None:
    index = svc.documents
    assert index is not None
    with pytest.raises(sqlite3.OperationalError), index._db() as db:
        db.execute("SELECT mid FROM words WHERE words MATCH 'a AND'")
    with pytest.raises(sqlite3.ProgrammingError), index._db() as db:
        db.execute("SELECT ?", ())


def test_a_damaged_index_is_made_again(svc: AccountService, look: Look) -> None:
    assert svc.documents is not None
    for file in svc.documents.path.parent.glob("attachments.db-*"):
        file.unlink()
    svc.documents.path.write_bytes(b"no database at all" * 1000)
    assert _ids(svc, "budget") == ["none"]  # what is in messages is found all the same
    look(svc)
    assert _ids(svc, "budget") == ["both", "none", "plan"]


def test_another_version_reads_everything_again(svc: AccountService, look: Look) -> None:
    assert svc.documents is not None
    with sqlite3.connect(svc.documents.path) as db:
        db.execute("DELETE FROM attached")
        db.execute(f"PRAGMA user_version = {attachments.VERSION - 1}")
    look(svc)
    assert _ids(svc, "elektrik") == ["bill"]


def test_says_how_far_it_is(tmp_path: Path, reader: AttachmentReader, look: Look,
                            monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    svc = _service(tmp_path)
    _deliver(
        svc, {**_mail("m1", {"a.pdf": made.pdf("x")}), **_mail("m2", {"a.pdf": made.pdf("x")})}
    )
    reading, go = threading.Event(), threading.Event()
    real = attachments._Program.read

    def slowly(self: attachments._Program, path: Path) -> tuple[str, bytes]:
        reading.set()
        assert go.wait(30)
        return real(self, path)

    monkeypatch.setattr(attachments._Program, "read", slowly)
    # Nothing was looked at so far, and how much there is is not known.
    assert svc.list_threads("word")["unsearched"] == {"left": 0, "total": 0, "stopped": ""}
    reader.look(svc)
    assert reading.wait(30)
    listed = svc.list_threads("word")
    assert listed["unsearched"] == {"left": 2, "total": 2, "stopped": ""}
    assert listed["looking"] is True
    assert not {"unsearched", "looking"} & svc.list_threads("in:inbox").keys()
    go.set()
    look(svc)
    assert not {"unsearched", "looking"} & svc.list_threads("word").keys()
    assert _service(tmp_path).documents.unsearched() is None  # type: ignore[union-attr]


def test_after_a_restart_it_is_known_that_some_are_unread(
    tmp_path: Path, reader: AttachmentReader, look: Look, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = _service(tmp_path)
    _deliver(svc, _mail("m", {"a.pdf": made.pdf("x")}))
    look(svc)
    _deliver(svc, _mail("n", {"a.pdf": made.pdf("x")}))
    monkeypatch.setattr(attachments, "ROOM", 1 << 60)
    look(svc)
    started = _service(tmp_path)
    assert started.documents
    assert started.documents.unsearched() == {"left": 0, "total": 0, "stopped": ""}
    monkeypatch.undo()
    monkeypatch.setattr(attachments._Program, "read", lambda self, path: ("killed", b""))
    look(started)  # all done, but for one that is to be tried again
    started = _service(tmp_path)
    assert started.documents and started.documents.unsearched() is not None
    monkeypatch.undo()
    _some_time_later(started)
    look(started)
    assert _service(tmp_path).documents.unsearched() is None  # type: ignore[union-attr]


def test_says_that_it_goes_on(tmp_path: Path, look: Look, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every search said "stopped" until all was read."""
    svc = _service(tmp_path)
    mail = {**_mail("m", {"a.pdf": made.pdf("x")}), **_mail("n", {"a.pdf": made.pdf("x")})}
    _deliver(svc, mail)
    monkeypatch.setattr(attachments, "ROOM", 1 << 60)
    look(svc)
    monkeypatch.undo()
    said = []
    real = attachments._Program.read

    def telling(self: attachments._Program, path: Path) -> tuple[str, bytes]:
        assert svc.documents
        said.append((svc.documents.unsearched(), svc.documents.looking))
        return real(self, path)

    monkeypatch.setattr(attachments._Program, "read", telling)
    look(svc)
    assert said[1] == ({"left": 1, "total": 2, "stopped": ""}, True)


def test_an_account_can_go_while_it_is_read(
    tmp_path: Path, reader: AttachmentReader, look: Look, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, other = _service(tmp_path), _service(tmp_path, "b")
    _deliver(svc, _mail("m", {"a.pdf": made.pdf("x")}))
    _deliver(other, _mail("o", {"a.pdf": made.pdf("other")}))
    reading = threading.Event()
    real = attachments._Program.read

    def stuck(self: attachments._Program, path: Path) -> tuple[str, bytes]:
        if path.name.startswith("m"):
            reading.set()
            return "ok", self._out.read()  # until the program is killed
        return real(self, path)

    monkeypatch.setattr(attachments._Program, "read", stuck)
    reader.look(svc)
    assert reading.wait(30)
    reader.look(other)
    began = time.monotonic()
    reader.drop("a")
    assert time.monotonic() - began < 5
    assert svc.documents and not svc.documents.find("x")
    look()
    assert _ids(other, "other") == ["o"]


def test_a_program_that_is_killed_is_started_again(
    tmp_path: Path, look: Look, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When memory runs out the system ends it. The message that it happened
    with is read another time, but not tried for ever."""
    svc = _service(tmp_path)
    mail = {**_mail("m", {"a.pdf": made.pdf("x")}), **_mail("n", {"a.pdf": made.pdf("next")})}
    _deliver(svc, mail)
    real = attachments._Program.read

    def killed(self: attachments._Program, path: Path) -> tuple[str, bytes]:
        if path.name.startswith("m"):
            self.kill()
            self._proc.wait()
        return real(self, path)

    monkeypatch.setattr(attachments._Program, "read", killed)
    look(svc)
    index = svc.documents
    assert index is not None
    assert _ids(svc, "next") == ["n"]
    assert index.unsearched() == {"left": 1, "total": 1, "stopped": ""}

    def tries() -> int:
        known = index.known("m@x")
        assert known
        return known.tries

    for _ in range(3):  # each sync brings a look, and memory may be short for a while
        svc.nm.run("tag", "+x", "--", "id:m@x", check=True)
        svc.nm.run("tag", "-x", "--", "id:m@x", check=True)
        look(svc)
    assert tries() == 1
    _some_time_later(svc)
    look(svc)
    assert tries() == 2
    _some_time_later(svc)
    look(svc)
    assert index.unsearched() is None and tries() == 0
    counts = index.counts()
    assert (counts["text"], counts["toolong"], sum(counts.values())) == (1, 1, 2)


def test_a_message_is_read_once_there_is_memory_for_it(
    tmp_path: Path, look: Look, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = _service(tmp_path)
    _deliver(svc, _mail("m", {"a.pdf": made.pdf("roomy")}))
    monkeypatch.setattr(attachments._Program, "read", lambda self, path: ("killed", b""))
    look(svc)
    assert _ids(svc, "roomy") == []
    monkeypatch.undo()
    _some_time_later(svc)
    look(svc)
    assert _ids(svc, "roomy") == ["m"]
    assert svc.documents and svc.documents.counts()["toolong"] == 0


def test_a_program_that_does_not_start_is_tried_again(
    tmp_path: Path, reader: AttachmentReader, look: Look, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = _service(tmp_path)
    _deliver(svc, _mail("m", {"a.pdf": made.pdf("started")}))
    real = attachments._Program.wait_ready

    def killed(self: attachments._Program) -> None:
        self.kill()
        real(self)

    monkeypatch.setattr(attachments._Program, "wait_ready", killed)
    monkeypatch.setattr(attachments, "LATER", 1)
    look(svc)
    unsearched = svc.list_threads("started")["unsearched"]
    assert unsearched["left"] == 1 and "does not start" in unsearched["stopped"]
    monkeypatch.setattr(attachments._Program, "wait_ready", real)
    until = time.monotonic() + 30  # and that without another sync
    while not _ids(svc, "started") and time.monotonic() < until:
        time.sleep(0.1)
    assert _ids(svc, "started") == ["m"]


def test_leaves_the_disk_to_the_mail(
    tmp_path: Path, look: Look, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = _service(tmp_path)
    _deliver(svc, _mail("m", {"a.pdf": made.pdf("room")}))
    monkeypatch.setattr(attachments, "ROOM", 1 << 60)
    look(svc)
    assert _ids(svc, "room") == []
    stopped = {"left": 1, "total": 1, "stopped": "less than 1 GB is free on the disk"}
    assert svc.list_threads("room")["unsearched"] == stopped
    monkeypatch.undo()
    look(svc)
    assert _ids(svc, "room") == ["m"]
    assert "unsearched" not in svc.list_threads("room")


def test_can_be_switched_off(tmp_path: Path, reader: AttachmentReader) -> None:
    svc = _service(tmp_path, attachment_search=False)
    _deliver(svc, _mail("m", {"a.pdf": made.pdf("off")}))
    reader.look(svc)
    assert reader._thread is None
    assert not svc.accounts.attachments("a").exists()
    assert svc.translate("off").query == "off"


def test_where_nothing_can_be_read_mail_is_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = _service(tmp_path)
    _deliver(svc, _mail("m", {"a.pdf": made.pdf("x")}, body="hello there"))

    def refuse(self: attachments._Program) -> None:
        raise attachments.Unreadable("it cannot be made safe here")

    monkeypatch.setattr(attachments._Program, "wait_ready", refuse)
    running = AttachmentReader()
    running.look(svc)
    with running._change:
        assert running._change.wait_for(lambda: running.unreadable, 30)
    running.look(svc)
    assert not running._waiting
    assert _ids(svc, "hello") == ["m"]
    # It is no news that will change: Settings says so, and not every search.
    assert not {"unsearched", "looking"} & svc.list_threads("hello").keys()
    running.stop()


def test_the_index_is_only_for_its_owner(svc: AccountService) -> None:
    assert svc.documents is not None
    assert svc.documents.path.stat().st_mode & 0o777 == 0o600


def test_names_are_made_harmless(tmp_path: Path) -> None:
    index = AttachmentText(tmp_path / "a.db")
    index.prepare()
    index.add("m@x", [Document("a\x00\n\u202e" + "b" * 999, "text", "words \ud800 here")])
    ((mid, name),) = index.find("here")
    assert (mid, name) == ("m@x", "a" + "b" * 199)


def test_translation_names_the_messages() -> None:
    def find(words: str, exact: bool) -> list[tuple[str, str]]:
        return [("a@x", "a.pdf"), ("a@x", "b.pdf"), ("\n", "bad")] if "inv" in words else []

    def q(query: str) -> str:
        return translate_query(query, find=find).query

    assert q("invoice") == '(invoice OR id:"a@x")'
    assert q("-invoice other") == '(NOT (invoice OR id:"a@x")) AND other'
    assert q('"invoice 1"') == '("invoice 1" OR id:"a@x")'
    assert q("from:invoice subject:invoice") == "from:invoice AND subject:invoice"
    assert q("{invoice b}") == '((invoice OR id:"a@x") OR b)'
    assert q("invoice NEAR paid") == "invoice NEAR paid"
    # These were operators to notmuch, and the brackets then an error.
    assert (
        q("invoice near inv-and-out")
        == '(invoice OR id:"a@x") AND "near" AND ("inv-and-out" OR id:"a@x")'
    )
    assert q("\u201cinvoice due\u201d x") == '("invoice due" OR id:"a@x") AND x'
    assert q('"invoice\n\u201c1"') == '("invoice  1" OR id:"a@x")'
    assert q("inv++ inv#") == "inv++ AND inv#"  # words to notmuch, and not to the other index
    assert q("invoice (€)") == '(invoice OR id:"a@x")'
    assert q("inv*") == '(inv* OR id:"a@x")'
    assert q("from:(invoice) subject:{invoice}") == "(from:invoice) AND (subject:invoice)"
    assert translate_query("invoice", find=find).attached == {"a@x": {"a.pdf": 1, "b.pdf": 1}}
