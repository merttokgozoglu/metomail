"""mbsync's state of a folder that was made again on the server. With mbsync and
a server: tests/integration/test_folder_made_anew.py."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from metomail import mbsync, mbsync_state
from metomail.mbsync_journal import JOURNAL, LOCK
from metomail.mbsync_state import fetch_from_the_first, start_over

HEAD = "FarUidValidity {}\nNearUidValidity 7\nMaxPulledUid {}\nMaxPushedUid 5\n\n"
PAIRS = "4 4 S\n5 5 \n"


def _folder(mail_dir: Path, name: str, validity: int = 1, pairs: str = PAIRS) -> Path:
    for sub in ("cur", "new", "tmp"):
        (mail_dir / name / sub).mkdir(parents=True, exist_ok=True)
    (mail_dir / name / mbsync.STATE).write_text(HEAD.format(validity, 5) + pairs)
    return mail_dir / name


def _state(folder: Path) -> str:
    return (folder / mbsync.STATE).read_text()


def test_only_a_new_uidvalidity_sets_the_last_number_back(tmp_path: Path) -> None:
    box, other = _folder(tmp_path, "Box"), _folder(tmp_path, "Box/Other")
    known: dict[str, int] = {}
    assert fetch_from_the_first(tmp_path, known) == set()  # seen for the first time
    assert known == {"Box": 1, "Box/Other": 1}
    _folder(tmp_path, "Box", validity=2)
    assert fetch_from_the_first(tmp_path, known) == {"Box"}
    assert _state(box) == HEAD.format(2, 0) + PAIRS  # and nothing else
    assert _state(other) == HEAD.format(1, 5) + PAIRS
    assert known == {"Box": 2, "Box/Other": 1}
    assert fetch_from_the_first(tmp_path, known) == set()
    assert not list(box.glob("*.metomail"))


def test_numbers_of_another_uidvalidity_are_no_numbers(tmp_path: Path) -> None:
    box = _folder(tmp_path, "Box")
    assert list(mbsync.numbers(box, 1)) == [(4, 4), (5, 5)]
    assert list(mbsync.numbers(box, 2)) == list(mbsync.numbers(tmp_path, 1)) == []


def test_pairs_without_a_message_here_go_with_the_old_numbers(tmp_path: Path) -> None:
    box = _folder(tmp_path, "Box", validity=2, pairs="1 1 S\n2 0 T\n3 0 \n0 4 \n10 10 \n20 0\n")
    assert fetch_from_the_first(tmp_path, {"Box": 1}) == {"Box"}
    assert _state(box) == HEAD.format(2, 0) + "1 1 S\n0 4 \n10 10 \n"


def test_it_waits_while_mbsync_has_something_to_finish(tmp_path: Path) -> None:
    box = _folder(tmp_path, "Box", validity=2)
    known = {"Box": 1}
    (box / JOURNAL).write_text("5\n+ 6 0\n")
    (box / f"{mbsync.STATE}.new").touch()
    (box / "new" / "1.here").touch()  # it may be on its way up
    assert fetch_from_the_first(tmp_path, known) == set() == start_over(tmp_path, {"Box"})
    assert _state(box) == HEAD.format(2, 5) + PAIRS
    assert known == {"Box": 1}  # not forgotten
    (box / f"{mbsync.STATE}.new").unlink()  # one that mbsync is done with
    assert fetch_from_the_first(tmp_path, known) == {"Box"}


def test_it_waits_while_another_mbsync_has_the_folder(tmp_path: Path) -> None:
    box = _folder(tmp_path, "Box", validity=2)
    known = {"Box": 1}
    hold = "import fcntl,sys; f=open(sys.argv[1],'a'); fcntl.lockf(f,fcntl.LOCK_EX); print(flush=True); input()"
    with subprocess.Popen(
        [sys.executable, "-c", hold, str(box / LOCK)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as other:
        assert other.stdout and other.stdout.readline()
        assert fetch_from_the_first(tmp_path, known) == set() == start_over(tmp_path, {"Box"})
        other.communicate(b"\n")
    assert known == {"Box": 1}
    assert fetch_from_the_first(tmp_path, known) == {"Box"}


@pytest.mark.parametrize("state", ["FarUidValidity 2\n", "FarUidValidity 2\n\n1 1 \n"])
def test_a_state_file_of_another_form_is_left_as_it_is(
    tmp_path: Path, state: str, caplog: pytest.LogCaptureFixture
) -> None:
    box = _folder(tmp_path, "Box")
    (box / mbsync.STATE).write_text(state)
    known = {"Box": 1}
    assert fetch_from_the_first(tmp_path, known) == set()
    assert _state(box) == state and known == {"Box": 1}
    assert "may lack messages" in caplog.text


def test_mbsync_begins_anew_only_with_a_refused_folder_without_a_message(tmp_path: Path) -> None:
    empty, full, fine = (_folder(tmp_path, n) for n in ("Empty", "Full", "Fine"))
    below = _folder(tmp_path, "Empty/Below")
    (below / "cur" / "1.x,U=1:2,S").touch()
    (full / "new" / "2.here").touch()
    strange = _folder(tmp_path, "Strange")
    (strange / "new").rmdir()  # who knows what is there
    outside = _folder(tmp_path.parent, f"{tmp_path.name}-outside")
    refused = {"Empty", "Full", "Strange", f"../{outside.name}", "Gone"}
    assert start_over(tmp_path, refused) == {"Empty"}
    assert not (empty / mbsync.STATE).exists()
    for folder in (full, fine, below, strange, outside):
        assert _state(folder) == HEAD.format(1, 5) + PAIRS


def test_an_interrupted_sync_goes_with_a_folder_without_a_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    box = _folder(tmp_path, "Box")
    (box / JOURNAL).write_text("5\n- 4 4\n")
    (box / f"{mbsync.STATE}.new").touch()
    left: list[set[str]] = []
    unlink = Path.unlink

    def noted(path: Path, missing_ok: bool = False) -> None:
        unlink(path, missing_ok)
        left.append({f.name for f in box.iterdir()} & {JOURNAL, mbsync.STATE})

    monkeypatch.setattr(Path, "unlink", noted)
    assert start_over(tmp_path, {"Box"}) == {"Box"}
    # Cut short anywhere, there is never a journal without its state file.
    assert left == [{mbsync.STATE}, {mbsync.STATE}, set()]
    (box / JOURNAL).write_text("5\n| 1 1\n")  # of a first sync, before any state
    assert start_over(tmp_path, {"Box"}) == {"Box"}


@pytest.mark.parametrize("name", ["Box", "Müşteri/2024", "A: B", "far side box C: D"])
def test_what_mbsync_says_of_a_folder_made_anew(name: str) -> None:
    for line in (
        f"Error: channel a-rest, far side box {name}: Unable to recover from UIDVALIDITY change.",
        f"Error: channel a-rest, far side box {name} (at UID 1): UIDVALIDITY genuinely changed.",
        f"Error: channel a-rest, far side box {name}: UIDVALIDITY genuinely changed (at UID 1).",
        f"Error: channel a-rest, far side box {name} (at UID 1): Unable to recover from both-sided"
        " UIDVALIDITY change, as it is genuine on at least one side.",
    ):
        assert mbsync.made_anew(line) == mbsync.failed_folder(line) == name
        # Here the files are another set: the server's folder is the same.
        assert mbsync.made_anew(line.replace("channel a-rest, far", "channel a-rest, near")) is None
    assert mbsync.made_anew(f"Error: channel a: far side box {name} cannot be opened.") is None


def test_a_full_disk_leaves_the_old_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    box = _folder(tmp_path, "Box", validity=2)

    def no_space(fd: int) -> None:
        raise OSError("No space left on device")

    monkeypatch.setattr(mbsync_state.os, "fsync", no_space)
    known = {"Box": 1}
    assert fetch_from_the_first(tmp_path, known) == set()
    assert _state(box) == HEAD.format(2, 5) + PAIRS and known == {"Box": 1}
    assert not (box / f"{mbsync.STATE}.metomail").exists()
