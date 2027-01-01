"""A folder that was deleted and made again on the server, under the same name.

Its UIDVALIDITY is new, and its numbers start again. mbsync accepts that when
nothing contradicts it, but goes on from the old folder's last number: messages
up to that one never came, and nothing said so. When messages from before are
still paired, it refuses the folder for good.
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from metomail import importer, mbsync
from metomail.accounts import Account, Accounts, Server
from metomail.service import AccountService
from metomail.settings import Settings
from metomail.store import Store
from metomail.sync import AccountWorker
from tests.integration.conftest import HOST, PASSWORD, PORT, imap

pytestmark = pytest.mark.integration

STEPS = 30  # more than the sync below has: 9 with isync 1.5, 20 or so with 1.4
ENDED = (100, 101)  # what mbsync exits with when told to end at a step


def _mail(n: int) -> bytes:
    return (
        f"From: a@test.invalid\r\nSubject: m{n}\r\nMessage-ID: <m{n}@test.invalid>\r\n"
        f"Date: Fri, 01 Jan 2027 10:00:00 +0000\r\n\r\nbody {n}\r\n"
    ).encode()


def _end_at(step: int) -> str:
    return f"-Ts{step}" if mbsync.version() >= (1, 5) else f"-Tj{step}"


def _names(*numbers: int) -> list[str]:
    return sorted(f"m{n}" for n in numbers)


class Mailbox:
    """An account with one folder to look at, Box, and its sync worker."""

    def __init__(self, root: Path, user: str, *numbers: int):
        settings = Settings(data_dir=root)
        settings.ensure_dirs()
        store = Store(settings.db_path)
        accounts = Accounts(store, settings)
        server = Server(HOST, int(PORT or 143), "none", user)
        account = Account(id="a", email=user, imap=server, roles={"inbox": "INBOX"}, prefix="")
        accounts.save(account, imap_password=PASSWORD)
        self.svc = AccountService(account, accounts, store)
        self.worker = AccountWorker(self.svc, interval=0)
        self.config = accounts.mbsyncrc("a")
        self.box = accounts.mail_dir("a") / "Box"
        self.server = imap(user)
        self.server.create("Box")
        self.append("Box", *numbers)
        self.sync()
        assert self.both() == (_names(*numbers), _names(*numbers))

    def append(self, folder: str, *numbers: int) -> None:
        for n in numbers:
            assert self.server.append(folder, None, None, _mail(n))[0] == "OK"  # type: ignore[arg-type]

    def only_here(self, n: int) -> None:
        """A message that is to go up with the next sync."""
        (self.box / "new" / f"{n}.here").write_bytes(_mail(n).replace(b"\r\n", b"\n"))

    def expunge(self, uids: str, only_marked: bool = False) -> None:
        self.server.select("Box")
        self.server.uid("STORE", uids, "+FLAGS", "(\\Deleted)")
        if not only_marked:
            self.server.expunge()
        self.server.select("INBOX", readonly=True)

    def mbsync(self, *options: str) -> int:
        command = ["mbsync", *options, "-c", str(self.config), "a"]
        return subprocess.run(command, capture_output=True, timeout=60).returncode

    def make_anew(self, *numbers: int) -> None:
        def validity() -> bytes:
            return self.server.status("Box", "(UIDVALIDITY)")[1][0]

        before = validity()
        assert self.server.delete("Box")[0] == "OK"
        assert self.server.create("Box")[0] == "OK"
        self.append("Box", *numbers)
        assert validity() != before

    def sync(self) -> dict:
        self.worker.sync()
        status = self.worker.status.to_dict()
        assert status["state"] == "idle", status
        return status

    def there(self, folder: str = "Box") -> list[str]:
        self.server.select(folder, readonly=True)
        _, data = self.server.uid("FETCH", "1:*", "(BODY.PEEK[HEADER.FIELDS (SUBJECT)])")
        self.server.select("INBOX", readonly=True)
        return sorted(re.findall(rb"m\d+", d[1])[0].decode() for d in data if isinstance(d, tuple))

    def files(self) -> dict[str, bytes]:
        """By name, without the number that mbsync gives a file it sees."""
        return {
            re.sub(r",U=\d+", "", f"{sub}/{f.name}"): f.read_bytes()
            for sub in ("cur", "new")
            for f in (self.box / sub).iterdir()
        }

    def both(self) -> tuple[list[str], list[str]]:
        """The messages on the server, and here."""
        here = [re.findall(rb"Subject: (m\d+)", raw)[0].decode() for raw in self.files().values()]
        return self.there(), sorted(here)

    def indexed(self) -> int:
        return self.svc.nm.count("folder:Box", include_excluded=True)


@pytest.mark.parametrize("updated", [False, True])
def test_a_folder_emptied_and_made_again_brings_all_it_has(
    tmp_path: Path, user: str, updated: bool
) -> None:
    box = Mailbox(tmp_path, user, 1, 2, 3)
    box.expunge("1:*")
    for _ in range(2):  # isync 1.5 forgets a pair only with the second
        box.sync()
    assert box.both() == ([], [])
    box.make_anew(11, 12, 13, 14, 15, 16)
    if updated:  # from a release that noted nothing about its folders
        box.svc.store.delete_meta("validity:a")
    box.only_here(20)
    for _ in range(3):  # all with the first, and no more of them later
        status = box.sync()
        assert (status["error"], status["behind"]) == ("", [])
        everything = _names(11, 12, 13, 14, 15, 16, 20)
        assert box.both() == (everything, everything)
        assert box.indexed() == 7


@pytest.mark.parametrize("interrupted", [False, True])
def test_so_does_one_made_again_right_after_it_was_emptied(
    tmp_path: Path, user: str, interrupted: bool
) -> None:
    """isync 1.5 still has the pairs then, and refused the folder for good
    though nothing was left here that could be lost."""
    box = Mailbox(tmp_path, user, 1, 2, 3)
    box.expunge("1:*")
    box.sync()
    if interrupted:
        box.mbsync(_end_at(1))
    box.make_anew(11, 12, 13, 14)
    for _ in range(2):
        status = box.sync()
        assert (status["error"], status["behind"]) == ("", [])
        assert box.both() == (_names(11, 12, 13, 14), _names(11, 12, 13, 14))


@pytest.mark.parametrize("only_marked", [False, True])
def test_a_folder_restored_with_one_message_more_brings_that_too(
    tmp_path: Path, user: str, only_marked: bool
) -> None:
    """Every message from before has its number again, so mbsync accepts the
    folder; the new one has a number that the old folder had used up. If its
    message was only marked as deleted there, mbsync still has half a pair."""
    box = Mailbox(tmp_path, user, 1, 2, 3, 4, 5, 6)
    box.expunge("2", only_marked)
    for _ in range(2):
        box.sync()
    box.make_anew(1, 12, 3, 4, 5, 6)
    for _ in range(2):
        status = box.sync()
        assert (status["error"], status["behind"]) == ("", [])
        assert box.both() == (_names(1, 12, 3, 4, 5, 6), _names(1, 12, 3, 4, 5, 6))


def test_a_first_sync_of_it_cut_short_anywhere_loses_and_doubles_nothing(
    tmp_path: Path, user: str
) -> None:
    def cut_short(step: int) -> int:
        box = Mailbox(tmp_path / str(step), f"s{step}-{user}", 1, 2, 3)
        box.expunge("1:*")
        for _ in range(2):
            box.sync()
        box.make_anew(11, 12, 13, 14)
        box.only_here(20)
        ended = box.mbsync(_end_at(step))
        assert ended in (0, *ENDED)
        seen = box.there()
        while time.sleep(0.3) or seen != (seen := box.there()):
            pass  # an upload can be on its way when mbsync ends
        for _ in range(2):
            status = box.sync()
            assert (status["error"], status["behind"]) == ("", []), (step, status)
            assert box.both() == (_names(11, 12, 13, 14, 20), _names(11, 12, 13, 14, 20)), step
        return ended

    with ThreadPoolExecutor(12) as pool:
        results = list(pool.map(cut_short, range(1, STEPS)))
    assert len([r for r in results if r in ENDED]) >= 8
    assert 0 in results  # and when the server died right after mbsync was done


@pytest.mark.parametrize("anew", [(3, 11, 12), ()])
def test_messages_from_before_stay_and_the_page_says_why(
    tmp_path: Path, user: str, anew: tuple[int, ...]
) -> None:
    """Some of them may be nowhere else any more, one has never been up, and one
    is in the new folder as well: nothing is removed, uploaded or fetched."""
    box = Mailbox(tmp_path / "data", user, 1, 2, 3)
    box.only_here(50)
    files = box.files()
    good = box.svc.store.get_json("behind:a", {})["synced"]
    box.make_anew(*anew)
    for n in (60, 61):
        box.append("INBOX", n)
        status = box.sync()
        assert status["error_kind"] == "partial"
        assert status["behind"] == [{"folder": "Box", "since": good, "anew": True}]
        assert "Box" in status["error"] and "made again" in status["error"]
        assert "will retry" not in status["error"]
        assert box.files() == files
        assert box.there() == _names(*anew)
        assert box.svc.nm.count(f"folder:INBOX subject:m{n}") == 1  # the rest goes on

    before = tmp_path / "before" / "Box"
    before.parent.mkdir()
    box.box.rename(before)
    for file in before.glob("*/*"):
        os.utime(file, (1_700_000_000, 1_700_000_000))
    status = box.sync()
    assert (status["error"], status["behind"]) == ("", [])
    assert box.both() == (_names(*anew), _names(*anew))
    report = importer.run_import(box.svc, before.parent)
    everything = _names(*{1, 2, 3, 50, *anew})
    assert report.imported == len(everything) - len(anew), report.to_dict()
    for _ in range(3):
        box.sync()
    assert box.both() == (everything, everything)


GUIDE = Path(__file__).parents[2] / "docs" / "deployment.md"


def _put_aside(data: Path, *folders: str) -> None:
    """What docs/deployment.md has one run in a container, here."""
    [script] = re.findall(r"alpine sh -ec '\n(.*?)'\n", GUIDE.read_text(), re.DOTALL)
    for written, meant in (
        ("/data/", f"{data}/"),
        ("/ID", "/a"),
        ('"Projects/2026" "Travel"', " ".join(f'"{f}"' for f in folders)),
    ):
        assert written in script
        script = script.replace(written, meant)
    subprocess.run(["sh", "-ec", script], check=True)


def test_the_guide_brings_mail_back_to_the_folder_it_was_in(
    tmp_path: Path, user: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Put aside by its own name only, Projects/2026 went into a new folder 2026,
    and Work/Sent into the account's own Sent."""
    box = Mailbox(tmp_path, user, 1)
    folders = ("Projects/2026", "Work/Sent", "Sent", "Box")
    for n, folder in enumerate(folders[:3], 1):
        box.server.create(folder)
        box.append(folder, 10 * n + 1, 10 * n + 2)
    box.server.create("Projects/2026/May")  # goes aside with the one above it
    box.append("Projects/2026/May", 51)
    box.sync()
    for n, folder in enumerate(folders, 1):
        assert box.server.delete(folder)[0] == "OK"
        assert box.server.create(folder)[0] == "OK"
        box.append(folder, 10 * n + 2 if n < 4 else 2, 10 * n + 3)
    listed = sorted(box.server.list()[1])  # type: ignore[type-var]
    for _ in range(2):
        status = box.sync()
        assert {b["folder"] for b in status["behind"]} == set(folders)
    told = [r.getMessage() for r in caplog.records if "made again, not synced" in r.getMessage()]
    assert told == [f"a: made again, not synced: {sorted(folders)}"]

    _put_aside(tmp_path, *folders)
    status = box.sync()
    assert (status["error"], status["behind"]) == ("", [])
    report = importer.run_import(box.svc, tmp_path / "before" / "a")
    assert report.imported == 4, report.to_dict()  # m11, m21, m31 and m1
    for _ in range(2):
        box.sync()
    assert box.there("Projects/2026") == _names(11, 12, 13)
    assert box.there("Projects/2026/May") == _names(51)
    assert box.there("Work/Sent") == _names(21, 22, 23)
    assert box.there("Sent") == _names(31, 32, 33)
    assert box.there("Box") == _names(1, 2, 43)
    assert sorted(box.server.list()[1]) == listed  # type: ignore[type-var]
