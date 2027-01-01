"""A sync that a crash or a power loss cut short loses no mail and doubles none.

mbsync is ended at every step it can be ended at (its own test option), and its
journal then broken as a power loss breaks it: what was not yet on disk is
gone, and NUL bytes or half a line are at its end. What is on disk by then was
read from its system calls (2027-01-01): isync 1.5 writes the marks of the
messages ("#") to disk before it stores the first one, isync 1.4 only the pairs
before them ("+").
"""

from __future__ import annotations

import logging
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from metomail import mbsync
from metomail.accounts import Account, Accounts, Server
from metomail.mbsync_journal import JOURNAL, mend
from metomail.settings import Settings
from metomail.store import Store
from tests.conftest import sync
from tests.integration import seed
from tests.integration.conftest import HOST, PASSWORD, PORT, imap, threads

pytestmark = pytest.mark.integration

STEPS = 60  # more than the sync below has
ENDED = (100, 101)  # what mbsync exits with when told to end at a step


def _end_at(step: int) -> str:
    return f"-Ts{step}" if mbsync.version() >= (1, 5) else f"-Tj{step}"


def _mail(n: int) -> bytes:
    return f"Subject: m{n}\r\nMessage-ID: <m{n}@test.invalid>\r\n\r\nbody {n}\r\n".encode()


class Mailbox:
    """One folder, on the server and here, with something to do for a sync:
    new mail on both sides, other flags on both, and a deletion."""

    def __init__(self, root: Path, user: str):
        settings = Settings(data_dir=root)
        settings.ensure_dirs()
        accounts = Accounts(Store(settings.db_path), settings)
        server = Server(HOST, int(PORT or 143), "none", user)
        account = Account(id="a", email=user, imap=server, roles={"inbox": "INBOX"}, prefix="")
        accounts.save(account, imap_password=PASSWORD)
        self.mail_dir = accounts.mail_dir("a")
        self.mail_dir.mkdir(parents=True, exist_ok=True)
        self.inbox = self.mail_dir / "INBOX"
        self.journal = self.inbox / JOURNAL
        self.config = mbsync.write_config(account, accounts)
        self.server = imap(user)
        self._append(0, 1, 2, 3)
        assert self.sync() == 0
        self._append(10, 11, 12)
        for n in (20, 21):
            (self.inbox / "new" / f"{n}.here").write_bytes(_mail(n).replace(b"\r\n", b"\n"))
        self.server.select("INBOX")
        self.server.uid("STORE", "1", "+FLAGS", "(\\Seen)")
        self.server.uid("STORE", "3", "+FLAGS", "(\\Deleted)")
        self.server.close()
        [starred] = (f for f in self.inbox.glob("*/*") if b"Subject: m1\n" in f.read_bytes())
        starred.rename(self.inbox / "cur" / (starred.name.partition(":")[0] + ":2,FS"))

    def _append(self, *numbers: int) -> None:
        for n in numbers:
            assert self.server.append("INBOX", None, None, _mail(n))[0] == "OK"  # type: ignore[arg-type]

    def sync(self, *options: str) -> int:
        command = ["mbsync", *options, "-c", str(self.config), "a"]
        return subprocess.run(command, capture_output=True, timeout=60).returncode

    def both(self) -> tuple[list[str], list[str]]:
        """Each message with its flags: on the server, and here."""
        self.server.select("INBOX", readonly=True)
        _, data = self.server.uid("FETCH", "1:*", "(FLAGS BODY.PEEK[HEADER.FIELDS (SUBJECT)])")
        there = []
        for item in data:
            if isinstance(item, tuple):
                flags = "".join(
                    f for f in "FS" if (b"\\Flagged", b"\\Seen")["FS".index(f)] in item[0]
                )
                there.append(re.findall(rb"m\d+", item[1])[0].decode() + flags)
        here = [
            re.findall(rb"Subject: (m\d+)", f.read_bytes())[0].decode() + f.name.partition(":2,")[2]
            for sub in ("cur", "new")
            for f in (self.inbox / sub).iterdir()
        ]
        return sorted(there), sorted(here)

    def settled(self) -> tuple[list[str], list[str]]:
        """The same once the server has done all that mbsync had asked of it: an
        upload can be on its way when mbsync ends."""
        seen = self.both()
        while True:
            time.sleep(0.3)
            if seen == (seen := self.both()):
                return seen


def _on_disk(lines: list[bytes]) -> int:
    """How many of a journal's lines a power loss cannot take."""
    marks = [i for i, line in enumerate(lines) if line.startswith(b"#")]
    if lines[0] == b"5\n":  # all marks, once anything follows them
        return marks[-1] + 1 if marks and len(lines) > marks[-1] + 1 else 0
    first = [i for i, line in enumerate(lines) if line[:1] in (b"#", b"F")]
    return first[0] if first else 0


def _broken(journal: bytes, how: str, step: int) -> bytes:
    """A journal as a power loss leaves it: the lines it took are NUL bytes,
    or one is there by half."""
    if how == "the next line":
        return journal + b"\0" * 11
    lines = journal.splitlines(keepends=True)
    kept = len(lines) - 1 if how == "the last line" else _on_disk(lines)
    whole = b"".join(lines[:kept])
    half = b"".join(lines[kept:])[: step % 5]
    return whole + half + b"\0" * (11 if step % 2 or not half else 0)


@pytest.mark.parametrize("lost", ["the next line", "the last line", "all not yet on disk"])
def test_a_sync_cut_short_anywhere_loses_nothing_and_doubles_nothing(
    tmp_path: Path, user: str, lost: str
) -> None:
    undisturbed = Mailbox(tmp_path / "0", user)
    assert undisturbed.sync() == 0 and undisturbed.sync() == 0
    there, here = undisturbed.both()
    assert there == here == ["m0S", "m10", "m11", "m12", "m1FS", "m20", "m21", "m3"]

    def cut_short(step: int) -> str:
        box = Mailbox(tmp_path / str(step), f"s{step}-{user}")
        if box.sync(_end_at(step)) not in ENDED or not box.journal.exists():
            return ""  # the sync was over
        box.journal.write_bytes(broken := _broken(box.journal.read_bytes(), lost, step))
        left_alone: set[Path] = set()
        before = box.settled()
        mend(box.mail_dir, left_alone)
        if left_alone:  # mail could double: nothing moves until someone has looked
            assert box.journal.read_bytes() == broken
            assert box.sync() == 1 and box.both() == before, (step, broken)
            return "left alone"
        assert box.journal.read_bytes() == broken[: broken.rstrip(b"\0").rfind(b"\n") + 1]
        assert (box.sync(), box.sync()) == (0, 0), (step, broken)
        assert box.both() == (there, here), (step, broken)
        return "mended"

    with ThreadPoolExecutor(12) as pool:
        results = [r for r in pool.map(cut_short, range(1, STEPS)) if r]
    assert len(results) >= 15  # the sync has about 20 steps, or 45 with isync 1.4
    assert "mended" in results
    if mbsync.version() >= (1, 5):
        assert "left alone" not in results
    print(f"{lost}: {len(results)} steps, {results.count('left alone')} left alone")


def test_a_folder_that_a_power_loss_blocked_syncs_again(
    app_client: TestClient, account: dict, user: str, caplog: pytest.LogCaptureFixture
) -> None:
    ctx = app_client.app.state.ctx  # type: ignore[attr-defined]
    conn = imap(user)
    for n in (1, 2):
        conn.append("Junk", None, None, _mail(n))  # type: ignore[arg-type]
    config = ctx.accounts.mbsyncrc(account["id"])
    junk = ctx.accounts.mail_dir(account["id"]) / "Junk"
    for step in range(1, 30):  # until one of the two is here, and noted
        command = ["mbsync", _end_at(step), "-c", str(config), account["id"]]
        assert subprocess.run(command, capture_output=True, timeout=60).returncode in ENDED
        if (junk / JOURNAL).exists() and b"\n> " in (junk / JOURNAL).read_bytes():
            break
    with open(junk / JOURNAL, "ab") as f:
        f.write(b"\0" * 11)
    broken = subprocess.run(
        ["mbsync", "-c", str(config), account["id"]], capture_output=True, text=True, timeout=60
    )
    assert broken.returncode == 1 and "incomplete journal entry" in broken.stderr

    with caplog.at_level(logging.WARNING, "metomail.mbsync"):
        status = sync(app_client, account["id"])
    assert (status["state"], status["error"], status["behind"]) == ("idle", "", [])
    assert "removed its last 11 bytes" in caplog.text
    conn.select("Junk", readonly=True)
    assert len(conn.search(None, "ALL")[1][0].split()) == seed.FOLDERS["Junk"] + 2
    assert mbsync.count_messages(junk) == seed.FOLDERS["Junk"] + 2
    nm = ctx.service(account["id"]).nm
    assert nm.count("folder:Junk", include_excluded=True) == seed.FOLDERS["Junk"] + 2


def test_a_folder_that_stays_blocked_is_named_with_its_last_sync(
    app_client: TestClient, account: dict, user: str
) -> None:
    ctx = app_client.app.state.ctx  # type: ignore[attr-defined]
    junk = ctx.accounts.mail_dir(account["id"]) / "Junk"
    good = ctx.store.get_json(f"behind:{account['id']}", {})["synced"]
    version = b"5" if mbsync.version() >= (1, 5) else b"4"
    content = version + b"\n+ 9 0\n\0\0\0\n\0"  # broken, and not only at its end
    (junk / JOURNAL).write_bytes(content)
    (junk / f"{mbsync.STATE}.new").touch()
    imap(user).append("INBOX", None, None, _mail(1))  # type: ignore[arg-type]
    for _ in range(2):  # the second sync knows it still
        status = sync(app_client, account["id"])
        assert (status["state"], status["error_kind"]) == ("idle", "partial"), status
        assert status["behind"] == [{"folder": "Junk", "since": good, "anew": False}]
    assert (junk / JOURNAL).read_bytes() == content
    assert threads(app_client, account["id"], "subject:m1")["total"] == 1  # the rest goes on
    (junk / JOURNAL).unlink()
    assert sync(app_client, account["id"])["behind"] == []
