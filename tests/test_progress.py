"""How far a sync is: measured against what the last one took."""

from __future__ import annotations

import itertools
import os
import subprocess
import sys

import pytest

from metomail import mbsync
from metomail.progress import CHECK, INDEX, LABELS, SEND, UPLOAD, Progress

ALL = "[Gmail]/All Mail"
GMAIL = [SEND, CHECK, INDEX, LABELS]


class Clock:
    now = 1000.0

    def __call__(self) -> float:
        return self.now


class Sync:
    """A sync of a Gmail account with 451,285 messages, as it was measured live
    (2027-01-01): a list of 2,280,000 bytes, and next to nothing else."""

    SIZE = 2_280_000

    def __init__(self, counts_bytes: bool = True) -> None:
        self.clock = Clock()
        self.read = 0
        self.counts_bytes = counts_bytes
        self.progress = Progress(self.clock)

    def start(self, memory: dict | None, first: bool = False, steps: list[str] = GMAIL) -> None:
        self.read = 0
        self.progress.begin(steps, memory or {}, first)
        self.progress.step(CHECK)
        self.progress.round(lambda: self.read if self.counts_bytes else None)

    def small(self, name: str = "[Gmail]/Sent Mail") -> None:
        self.progress.folder(name)
        self.progress.asked()
        self.read += 30_000
        self.clock.now += 2
        self.progress.near(5541)
        self.progress.far(5541)
        self.progress.pulling()

    def ask(self, name: str = ALL) -> None:
        self.progress.folder(name)
        self.read += 6_917_298  # mbsync's own notes about the folder
        self.clock.now += 4
        self.progress.asked()
        self.progress.near(451_285)

    def go_on(self, seconds: float, share: float) -> dict:
        self.clock.now += seconds
        self.read += int(self.SIZE * share)
        return self.progress.snapshot()

    def end(self, new: int = 0) -> dict:
        self.progress.far(451_285 + new)
        self.progress.pulling()
        self.clock.now += 1
        for step, seconds in ((INDEX, 1), (LABELS, 2)):
            self.progress.step(step)
            self.clock.now += seconds
        memory = self.progress.finish(True)
        assert memory is not None
        return memory

    def whole(self, memory: dict | None, seconds: float = 170) -> dict:
        self.start(memory)
        self.small()
        self.ask()
        self.go_on(seconds, 1)
        return self.end()


def test_the_first_sync_says_what_it_does_and_that_it_knows_no_end() -> None:
    s = Sync()
    s.start(None)
    s.small()
    s.ask()
    at = s.go_on(60, 0.4)
    assert (at["step"], at["steps"], at["total"]) == (2, 4, 451_285)
    assert (at["percent"], at["eta_seconds"]) == (None, None)


def test_the_next_sync_is_measured_by_what_mbsync_has_read() -> None:
    s = Sync()
    memory = s.whole(None, seconds=170)
    s.start(memory)
    s.small()
    s.ask()
    # Slower than last time: the clock alone would say 50 %, and 85 s left.
    at = s.go_on(85, 0.35)
    assert at["percent_of"] == "sync"
    assert 34 <= at["percent"] <= 40
    assert 155 <= at["eta_seconds"] <= 165
    at = s.go_on(150, 0.6)
    assert 93 <= at["percent"] <= 97
    assert at["eta_seconds"] <= 20


def test_the_percentage_only_grows_and_the_time_left_shrinks() -> None:
    s = Sync()
    memory = s.whole(None)
    s.start(memory)
    seen = [s.progress.snapshot()]
    s.small()
    seen.append(s.progress.snapshot())
    s.ask()
    seen += [s.go_on(8.5, 0.05) for _ in range(20)]
    s.progress.far(451_285)
    s.progress.pulling()
    for step in (INDEX, LABELS):
        s.progress.step(step)
        seen.append(s.progress.snapshot())
    percents = [a["percent"] for a in seen]
    assert percents == sorted(percents) and percents[0] == 0 and percents[-1] >= 97
    left = [a["eta_seconds"] for a in seen]
    assert all(b <= a + 1 for a, b in itertools.pairwise(left)), left
    assert abs(left[0] - 180) < 10 and left[-1] <= 2


def test_where_no_bytes_are_known_the_clock_has_to_do() -> None:
    s = Sync(counts_bytes=False)
    memory = s.whole(None, seconds=100)
    assert "bytes" not in memory["folders"][ALL]
    s.start(memory)
    s.small()
    s.ask()
    at = s.go_on(50, 0.1)
    assert 48 <= at["percent"] <= 56 and 45 <= at["eta_seconds"] <= 60
    at = s.go_on(150, 0.1)  # twice as long as last time: it does not know any more
    assert (at["percent"], at["percent_of"], at["eta_seconds"]) == (None, "sync", None)


def test_a_sync_on_a_much_faster_line_does_not_mislead_for_long() -> None:
    s = Sync()
    memory = s.whole(None, seconds=2)
    s.start(memory)
    s.small()
    s.ask()
    at = s.go_on(20, 0.1)
    assert 175 <= at["eta_seconds"] <= 190
    at = s.go_on(80, 0.4)
    assert 48 <= at["percent"] <= 56 and 95 <= at["eta_seconds"] <= 110


def test_a_list_that_is_longer_than_the_last_one_is_admitted() -> None:
    s = Sync()
    memory = s.whole(None)
    s.start(memory)
    s.small()
    s.ask()
    assert s.go_on(170, 1.02)["percent"] <= 99
    at = s.go_on(170, 1)
    assert (at["percent"], at["eta_seconds"]) == (None, None)


def test_a_server_that_does_not_begin_gives_no_false_hope() -> None:
    """The list took 2 seconds, and now nothing has come for longer than that:
    99 % and "a few seconds left" stood there for as long as it lasted."""
    s = Sync()
    memory = s.whole(None, seconds=2)
    s.start(memory)
    s.ask()
    before = s.go_on(2, 0)["percent"]
    assert s.go_on(3, 0)["percent"] == before <= 50
    assert s.go_on(5, 0)["eta_seconds"] is None
    assert s.go_on(1, 0.2)["percent"] < 60


def test_new_mail_is_announced_and_adds_its_time() -> None:
    s = Sync()
    memory = s.whole(None)
    s.start(memory)
    s.small()
    s.ask()
    s.go_on(170, 1)
    s.progress.far(451_285 + 300)
    s.progress.pulling()
    at = s.progress.snapshot()
    assert at["downloading"] == 300
    assert 55 <= at["eta_seconds"] <= 70  # 0.2 s each


def test_mail_that_never_comes_is_not_new_each_time() -> None:
    """Marked as deleted by another program, it stays on the server and mbsync
    does not fetch it: every sync said "Downloading 40 new messages"."""
    s = Sync()
    memory = s.whole(None)
    for far, new in ((451_285, 0), (451_286, 1), (451_286, 0)):
        s.start(memory)
        s.progress.folder(ALL)
        s.progress.asked()
        s.progress.near(451_245 + (far - 451_285) * (new == 0))
        s.go_on(170, 1)
        s.progress.far(far)
        s.progress.pulling()
        assert s.progress.snapshot()["downloading"] == new
        done = s.progress.finish(True)
        assert done is not None and "per_message" not in done
        memory = done


def test_a_wait_the_server_asked_for_is_not_progress() -> None:
    s = Sync()
    memory = s.whole(None)
    s.start(memory)
    s.small()
    s.ask()
    assert s.go_on(150, 0.9)["percent"] > 80
    s.progress.wait()
    for _ in range(3):
        s.clock.now += 20
        at = s.progress.snapshot()
        assert (at["step"], at["percent"], at["eta_seconds"]) == (2, None, None)
    s.progress.round(lambda: s.read)
    at = s.progress.snapshot()
    assert at["percent"] == 0 and at["eta_seconds"] > 160


def test_a_first_download_counts_the_messages_of_the_folder() -> None:
    s = Sync()
    s.start(None, first=True)
    s.progress.folder("INBOX")
    s.progress.asked()
    s.progress.near(0)
    s.progress.far(180_000)
    s.progress.pulling()
    at = s.progress.snapshot()
    assert (at["percent"], at["percent_of"], at["eta_seconds"]) == (0, "folder", None)
    s.clock.now += 1000
    s.progress.here("INBOX", 18_000)
    at = s.progress.snapshot()
    assert (at["percent"], at["done"], at["total"]) == (10, 18_000, 180_000)
    assert at["eta_seconds"] == 9000
    s.clock.now += 100  # nothing was counted since; the clock goes on
    assert s.progress.snapshot()["eta_seconds"] == 8900
    # The next folder has begun while the files of this one were counted.
    s.progress.folder("Sent")
    s.progress.asked()
    s.progress.near(0)
    s.progress.far(5541)
    s.progress.pulling()
    s.progress.here("INBOX", 180_000)
    at = s.progress.snapshot()
    assert (at["percent"], at["done"]) == (0, 0)
    after = s.progress.finish(True)
    assert after is not None and after["per_message"] == round(1000 / 18_000, 4)


def test_a_first_download_goes_on_where_it_was_after_a_restart() -> None:
    s = Sync()
    s.start(None, first=True)
    s.ask()
    s.progress.near(90_000)
    s.progress.far(180_000)
    s.progress.pulling()
    assert s.progress.snapshot()["percent"] == 50


def test_queued_changes_are_counted() -> None:
    s = Sync()
    s.progress.begin(GMAIL, s.whole(None))
    s.progress.count(0, 12)
    s.clock.now += 6
    s.progress.count(3)
    at = s.progress.snapshot()
    assert (at["step"], at["done"], at["total"]) == (1, 3, 12)
    assert at["eta_seconds"] >= 18 + 170
    s.progress.count(15)  # four more were queued meanwhile
    assert s.progress.snapshot()["eta_seconds"] >= 170


def test_an_upload_after_the_sync_is_a_step_of_its_own() -> None:
    s = Sync()
    s.progress.begin(GMAIL, s.whole(None))
    for step in (CHECK, INDEX, LABELS):
        s.progress.step(step)
    s.progress.step(UPLOAD)
    s.progress.count(100, 400)
    at = s.progress.snapshot()
    assert (at["step"], at["steps"], at["done"], at["total"]) == (5, 5, 100, 400)
    # It ends after two minutes, done or not: no percentage, no time.
    assert (at["percent"], at["eta_seconds"]) == (None, None)


def test_a_folder_that_failed_keeps_what_was_known_of_it() -> None:
    s = Sync()
    memory = s.whole(None)
    s.start(memory)
    s.small()
    s.progress.folder(ALL)  # and the connection breaks
    s.progress.step(INDEX)
    after = s.progress.finish(True, whole=False)
    assert after is not None
    assert after["folders"][ALL] == memory["folders"][ALL]
    s.start(memory)
    assert s.progress.finish(False) is None


def test_what_may_not_all_have_come_is_not_remembered_as_here() -> None:
    s = Sync()
    memory = s.whole(None)
    s.start(memory)
    s.ask()
    s.go_on(170, 1)
    s.progress.far(451_335)
    s.progress.pulling()
    after = s.progress.finish(True, whole=False)
    assert after is not None and after["folders"][ALL]["messages"] == 451_285


def test_waiting_for_an_answer_is_not_progress() -> None:
    """A server that held the connection for 25 s: 98 %, a few seconds left."""
    s = Sync()
    memory = s.whole(None, seconds=2)
    s.start(memory)
    left = s.progress.snapshot()["eta_seconds"]
    for seconds, says in ((1, (0, left)), (3, (0, left)), (2, (None, None)), (20, (None, None))):
        s.clock.now += seconds  # it connects
        at = s.progress.snapshot()
        assert (at["percent"], at["eta_seconds"]) == says
    s.small()
    s.progress.folder(ALL)  # which took 4 s to open
    s.clock.now += 3
    before = s.progress.snapshot()["percent"]
    s.clock.now += 5
    assert s.progress.snapshot()["percent"] <= before + 5
    s.clock.now += 5
    assert s.progress.snapshot()["eta_seconds"] is None


def test_a_login_refused_for_now_does_not_count_either() -> None:
    s = Sync()
    s.start(s.whole(None))
    s.progress.wait()
    s.clock.now += 60
    s.progress.round()
    at = s.progress.snapshot()
    assert at["percent"] == 0 and at["eta_seconds"] > 160


def test_one_slow_change_is_not_nearly_done() -> None:
    s = Sync()
    s.progress.begin(GMAIL, s.whole(None, seconds=2))
    s.progress.count(0, 1)
    s.clock.now += 1
    s.progress.snapshot()
    s.clock.now += 20
    assert s.progress.snapshot()["eta_seconds"] is None


def test_much_new_mail_takes_the_percentage_back_once() -> None:
    """It said "99% · about 7 min left" for seven minutes."""
    s = Sync()
    memory = s.whole(None)
    s.start(memory)
    s.small()
    s.ask()
    assert s.go_on(170, 1)["percent"] >= 95
    s.progress.far(453_285)
    s.progress.pulling()
    at = s.progress.snapshot()
    assert 28 <= at["percent"] <= 32 and at["eta_seconds"] > 400
    s.clock.now += 200
    assert 60 <= s.progress.snapshot()["percent"] <= 70


def test_mail_that_came_unseen_teaches_no_wrong_pace() -> None:
    """As many were deleted elsewhere as came: nothing looked new, and the 24 s
    of the download were expected of every later sync."""
    s = Sync()
    memory = s.whole(None)
    usual = memory["folders"][ALL]["after"]
    s.start(memory)
    s.small()
    s.ask()
    s.go_on(170, 1)
    s.progress.far(451_285)
    s.progress.pulling()
    s.clock.now += 24
    s.progress.step(INDEX)
    after = s.progress.finish(True)
    assert after is not None and after["folders"][ALL]["after"] <= usual + 1


def test_a_new_folder_has_no_time_to_exceed() -> None:
    s = Sync()
    s.start(s.whole(None))
    s.progress.folder("2026")
    s.clock.now += 1
    assert s.progress.snapshot()["eta_seconds"] > 170
    s.progress.asked()
    s.clock.now += 3
    s.progress.near(0)
    s.progress.far(500)
    s.progress.pulling()
    at = s.progress.snapshot()
    assert at["downloading"] == 500 and at["eta_seconds"] > 260


def test_a_few_large_messages_do_not_set_the_pace() -> None:
    s = Sync()
    s.start(None, first=True)
    for name, messages, seconds in (("INBOX", 50_000, 5000), ("Scans", 8, 240)):
        s.progress.folder(name)
        s.progress.asked()
        s.progress.near(0)
        s.progress.far(messages)
        s.progress.pulling()
        s.clock.now += seconds
        s.progress.here(name, messages)
    after = s.progress.finish(True)
    assert after is not None and after["per_message"] == pytest.approx(0.105, abs=0.001)


def test_the_first_labels_are_counted_but_not_what_follows() -> None:
    s = Sync()
    s.start(None, first=True)
    s.progress.step(LABELS)
    s.progress.count(0, 40)
    assert s.progress.snapshot()["eta_seconds"] is None
    s.clock.now += 10
    s.progress.count(20, 40)
    at = s.progress.snapshot()
    assert (at["percent"], at["percent_of"], at["eta_seconds"]) == (50, "step", 10)
    s.progress.count(40, 40)
    at = s.progress.snapshot()
    assert (at["percent"], at["eta_seconds"]) == (None, None)


def _quick(s: Sync, memory: dict, seconds: float = 2) -> dict:
    """A sync in which All Mail's list did not have to be waited for."""
    s.start(memory)
    s.progress.quick({ALL})
    s.small()
    s.ask()
    s.go_on(seconds, 1)
    return s.end()


def test_a_list_that_is_not_waited_for_is_measured_by_others_like_it() -> None:
    s = Sync()
    memory = _quick(s, s.whole(None, seconds=170))
    s.start(memory)
    at = s.progress.snapshot()
    assert at["eta_seconds"] <= 15, "the last sync was quick, and so will this one be"
    assert memory["folders"][ALL]["list"] == 170, "what the whole list takes is still known"
    # It is not, after all: the day is over.
    s.progress.quick(set())
    s.small()
    s.ask()
    at = s.go_on(17, 0.1)
    assert at["percent"] <= 20
    assert 145 <= at["eta_seconds"] <= 170
    s.go_on(153, 0.9)
    memory = s.end()
    assert memory["folders"][ALL]["list"] == 170
    assert memory["quick"][ALL]["list"] == 2


def test_the_first_list_that_is_not_waited_for_promises_nothing_wrong() -> None:
    s = Sync()
    memory = s.whole(None, seconds=170)
    s.start(memory)
    assert s.progress.snapshot()["eta_seconds"] > 150
    s.progress.quick({ALL})
    assert s.progress.snapshot()["eta_seconds"] <= 15
    s.small()
    s.ask()
    at = s.go_on(1, 0.5)
    assert at["total"] == 451_285
    assert at["downloading"] == 0


def test_a_whole_list_that_nobody_expected_is_not_taken_for_a_quick_one() -> None:
    s = Sync()
    memory = _quick(s, s.whole(None, seconds=170))
    s.start(memory)
    s.progress.quick({ALL})
    s.small()
    s.ask()
    s.go_on(1, 0)
    s.progress.whole(ALL)
    s.progress.whole("Archive")  # one that was not expected to be quick
    at = s.go_on(16, 0.1)
    assert at["percent"] <= 20
    assert 145 <= at["eta_seconds"] <= 170
    s.go_on(153, 0.9)
    memory = s.end()
    assert memory["folders"][ALL]["list"] == 170
    assert memory["quick"][ALL]["list"] == 2


def test_new_mail_is_counted_from_what_the_server_had_last_time_either_way() -> None:
    s = Sync()
    memory = s.whole(None, seconds=170)
    s.start(memory)
    s.progress.quick({ALL})
    s.ask()
    s.go_on(1, 1)
    s.progress.far(451_285 + 300)
    s.progress.pulling()
    assert s.progress.snapshot()["downloading"] == 300
    memory = s.progress.finish(True)
    assert memory is not None
    assert memory["folders"][ALL]["messages"] == 451_585


def test_a_folder_that_is_gone_is_forgotten() -> None:
    s = Sync()
    memory = s.whole(s.whole(None))
    s.start(memory)
    s.ask()
    s.go_on(170, 1)
    assert list(s.end()["folders"]) == [ALL]


def test_nothing_is_said_of_a_sync_without_steps() -> None:
    p = Progress()
    p.count(1, 2)
    p.step(INDEX)
    at = p.snapshot()
    assert (at["step"], at["steps"], at["percent"], at["eta_seconds"]) == (0, 0, None, None)
    assert p.finish(True) is None


@pytest.mark.skipif(not os.path.exists("/proc/self/io"), reason="needs Linux's /proc")
def test_the_bytes_another_process_has_read() -> None:
    code = "import sys; sys.stdin.read(50000); print('x', flush=True); sys.stdin.read()"
    with subprocess.Popen(
        [sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    ) as proc:
        assert proc.stdin and proc.stdout
        before = mbsync.bytes_read(proc.pid)
        proc.stdin.write("y" * 60000)
        proc.stdin.flush()
        proc.stdout.readline()
        after = mbsync.bytes_read(proc.pid)
        assert before is not None and after is not None and after - before >= 50000
        proc.stdin.close()
        proc.wait()
    assert mbsync.bytes_read(proc.pid) is None


def test_the_lines_mbsync_writes() -> None:
    # isync 1.5.1 through a pipe, 2027-01-01.
    lines = {
        "Opening far side box [Gmail]/All Mail...": ("folder", ALL, 0),
        "Loading far side box...": ("listing", "", 0),
        "near side: 20000 messages, 0 recent": ("near_count", "", 20000),
        "far side: 20001 messages, 1 recent": ("far_count", "", 20001),
        "Synchronizing...": ("pulling", "", 0),
    }
    for line, (kind, value, count) in lines.items():
        event = mbsync.parse_line(line)
        assert (event.kind, event.value, event.count) == (kind, value, count), line
    assert mbsync.parse_line("Loading near side box...").kind == "line"
