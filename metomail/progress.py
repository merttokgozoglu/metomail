"""How far a sync is, and how long it will still take.

Nearly all of a sync is one wait. mbsync asks the server for the list of a
folder's messages and says nothing until it has all of it, and for a large
mailbox that is minutes: 130 to 185 seconds of every sync for the 451,000
messages in one Gmail account's All Mail, with one or two seconds for
everything else (live, 2027-01-01).

The bytes mbsync has read by then do tell. The list has the same size every
time (9,629,000 and 9,627,232 bytes read in two syncs), while the time it takes
differs by half. So a sync remembers for each folder how many bytes and how
many seconds its list took, and the next one is measured against that. Where
the system does not show another process's bytes (anything but Linux), the
clock has to do.

The percentage follows from the time left: it is the share of the whole time
that has passed.

A large folder is usually quick, because the server only tells what has changed
(lists.py), and once a day takes its whole time. What each way takes is kept
apart, under "quick" and "folders".

``percent_of`` says what the answer is about: the whole ``sync`` once an earlier
one has shown what to expect; during a first download, when nobody knows yet
what the other folders hold, only the ``folder`` that comes down, or the
``step`` if it is another one. What cannot be known is None, never a guess.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

SEND, CHECK, INDEX, LABELS, UPLOAD = "send", "check", "index", "labels", "upload"

# Until this account has shown its own pace: seconds to send one queued change,
# and to download one message (27,000 in 90 minutes from Gmail, 2026-12-21).
PER_CHANGE, PER_MESSAGE = 1.0, 0.2
# From this share of a list on, its own pace tells how long it will take, and
# not the last one's. In a recorded sync of 182 seconds the time left was then
# 11 seconds off on average; trusting the last one until the end, a sync on a
# faster line made that 58.
TELLING = 0.1
# What takes this much longer than the last time, or a list this much longer
# than the last one, has no known end.
OVERDUE, LONGER = 1.5, 1.05
# Seconds too few to say anything about.
HOLD = 5.0


@dataclass
class _Folder:
    """One folder in the round of mbsync that is running."""

    name: str
    began: float
    asked: float | None = None  # when mbsync asked for the list
    base: int | None = None  # bytes it had read by then
    listed: float | None = None  # when it had the list
    size: int | None = None  # bytes of the list
    far: int = 0
    near: int = 0
    pulling: float | None = None  # when it began to download what is new
    new: int = 0  # at least so many are
    arrived: int = 0  # of those, seen here so far
    arrived_at: float = 0.0


_KINDS = ("folders", "quick")


def _mean(old: float | None, new: float) -> float:
    return new if old is None else (old + new) / 2


class Progress:
    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._lock = threading.Lock()  # the web UI asks while the worker tells
        self._read: Callable[[], int | None] = lambda: None
        self._steps: list[str] = []
        self._clear({}, False)

    def _clear(self, memory: dict[str, Any], first: bool) -> None:
        self._at = 0
        self._began = self._since = self._called = self._clock()
        self._memory = memory
        self._took: dict[str, float] = {}
        self._first = first
        self._folder: _Folder | None = None
        self._seen: dict[str, dict[str, float]] = {}
        self._quick = set(memory.get("quick") or {})  # as the last time
        self._done = self._total = 0
        self._came, self._coming = 0, 0.0  # messages downloaded, and the seconds
        self._top = 0.0
        self._waiting = False

    # --- what the worker tells -----------------------------------------------

    def begin(self, steps: list[str], memory: dict[str, Any], first: bool = False) -> None:
        """A sync starts. ``memory`` is what :meth:`finish` returned last time,
        ``first`` says that the account's mail still comes down for the first time."""
        with self._lock:
            self._clear(memory if isinstance(memory, dict) else {}, first)
            self._steps = list(steps)

    def step(self, name: str, total: int = 0) -> None:
        """The next step starts, with ``total`` things to do if they can be counted."""
        with self._lock:
            if not self._steps:
                return
            now = self._clock()
            self._leave(now)
            if name not in self._steps:
                self._steps.append(name)
            self._at, self._began = self._steps.index(name), now
            self._done, self._total = 0, total

    def count(self, done: int, total: int | None = None) -> None:
        with self._lock:
            self._done = done
            self._total = self._total if total is None else total

    def round(self, read: Callable[[], int | None] | None = None) -> None:
        """mbsync starts on all folders, for the first time in this sync or
        again. ``read`` tells how many bytes it has read."""
        with self._lock:
            self._called = self._clock()
            if self._waiting or self._folder or self._seen:
                self._since, self._top = self._called, 0.0  # all over again
            self._folder, self._seen, self._waiting = None, {}, False
            self._read = read or (lambda: None)

    def wait(self) -> None:
        """The server cut the round off, and wants a pause before the next."""
        with self._lock:
            self._waiting = True

    def quick(self, folders: set[str]) -> None:
        """The folders whose lists will not be waited for in the next round."""
        with self._lock:
            if folders != self._quick:
                self._quick, self._top = set(folders), 0.0

    def whole(self, folder: str) -> None:
        """The whole list of one of them comes from the server after all."""
        with self._lock:
            if folder in self._quick:
                self._quick, self._top = self._quick - {folder}, 0.0

    def reads(self, read: Callable[[], int | None]) -> None:
        with self._lock:
            self._read = read

    def folder(self, name: str) -> None:
        with self._lock:
            now = self._clock()
            self._close_folder(now)
            self._folder = _Folder(name, now)

    def asked(self) -> None:
        """mbsync has asked the server for the list of the folder's messages."""
        with self._lock:
            if self._folder:
                self._folder.asked, self._folder.base = self._clock(), self._read()

    def far(self, messages: int) -> None:
        """The list is here: the server has so many messages in the folder."""
        with self._lock:
            f = self._folder
            if f is None:
                return
            f.far, f.listed = messages, self._clock()
            read = self._read()
            if read is not None and f.base is not None and read > f.base:
                f.size = read - f.base

    def near(self, messages: int) -> None:
        with self._lock:
            if self._folder:
                self._folder.near = messages

    def pulling(self) -> None:
        """Both sides are known, and mbsync downloads what is new."""
        with self._lock:
            f = self._folder
            if f is None:
                return
            f.pulling = f.arrived_at = self._clock()
            # Some of what the server had last time may never come: mail that
            # another program marked as deleted, or that the server will not
            # hand out. And what was deleted there since still counts as here.
            # So this many are new at least, and maybe more.
            missing = max(0, int(self._known(f.name).get("messages", 0)) - f.near)
            f.new = max(0, f.far - f.near - missing)
            if f.new * self._per_message() > HOLD:
                self._top = 0.0  # much more to do than it looked: say so

    def here(self, folder: str, messages: int) -> None:
        """So many messages are in the folder now."""
        with self._lock:
            f = self._folder
            if f is None or f.name != folder or f.pulling is None:
                return
            if messages - f.near > f.arrived:
                f.arrived, f.arrived_at = min(f.new, messages - f.near), self._clock()

    def finish(self, learn: bool, whole: bool = True) -> dict[str, Any] | None:
        """The sync is over. Returns what to remember for the next one, or None
        if this one says nothing about how long they take. Not ``whole``: a
        folder failed, and what is known of it stays."""
        with self._lock:
            if not self._steps:
                return None
            self._leave(self._clock())
            self._steps = []
            self._read = lambda: None
            if not learn:
                return None
            if self._came:
                pace = _mean(self._memory.get("per_message"), self._coming / self._came)
                self._memory = {**self._memory, "per_message": round(pace, 4)}
            folders = self._seen
            if not whole:  # and what the server has may not all have come
                known = {name: self._known(name) for name in folders}
                folders = {**(self._memory.get("folders") or {}), **folders}
                for name, old in known.items():
                    folders[name] = {k: v for k, v in folders[name].items() if k != "messages"}
                    if "messages" in old:
                        folders[name]["messages"] = old["messages"]
            whole_list, quick = {}, {}
            for name, seen in folders.items():
                # Only the folders of this sync: others are gone.
                last = {kind: (self._memory.get(kind) or {}).get(name) for kind in _KINDS}
                last["quick" if name in self._quick else "folders"] = seen
                if last["folders"]:
                    whole_list[name] = {**last["folders"]}
                    if "messages" in seen:
                        whole_list[name]["messages"] = seen["messages"]
                if last["quick"]:
                    quick[name] = last["quick"]
            return {
                "steps": {**(self._memory.get("steps") or {}), **self._took},
                "folders": whole_list,
                **({"quick": quick} if quick else {}),
                **{k: v for k, v in self._memory.items() if k in ("per_change", "per_message")},
            }

    # --- keeping the books ---------------------------------------------------

    def _leave(self, now: float) -> None:
        """The running step ends."""
        name, took = self._steps[self._at], now - self._began
        if name == CHECK:
            self._close_folder(now)
        elif name == SEND and self._done:
            pace = _mean(self._memory.get("per_change"), took / self._done)
            self._memory = {**self._memory, "per_change": round(pace, 3)}
        elif name in (INDEX, LABELS) and not self._total:
            # One long enough to be counted (the first labels) is no measure.
            self._took[name] = round(took, 2)

    def _close_folder(self, now: float) -> None:
        f, self._folder = self._folder, None
        if f is None:
            return
        old = self._known(f.name)
        if f.asked is None or f.listed is None:  # it failed: nothing learned
            if old:
                self._seen[f.name] = old
            return
        if f.arrived and f.pulling is not None:  # counted, in a first download
            self._came += f.arrived
            self._coming += f.arrived_at - f.pulling
        after = (f.pulling if f.new and f.pulling is not None else now) - f.listed
        if "after" in old:
            # It says nothing where new mail came, and little where it took so
            # long that more must have come than it seemed.
            usual = old["after"]
            after = usual if f.new else _mean(usual, min(after, usual * OVERDUE + 1))
        seen: dict[str, float] = {
            "before": round(_mean(old.get("before"), f.asked - f.began), 2),
            "list": round(_mean(old.get("list"), f.listed - f.asked), 2),
            "after": round(after, 2),
            "messages": f.far,
        }
        if size := f.size or old.get("bytes"):
            seen["bytes"] = size
        self._seen[f.name] = seen

    def _known(self, folder: str) -> dict[str, float]:
        known: dict[str, float] = (self._memory.get("folders") or {}).get(folder) or {}
        if folder in self._quick:
            quick = (self._memory.get("quick") or {}).get(folder) or {}
            return {**quick, **{k: v for k, v in known.items() if k == "messages"}}
        return known

    def _per_message(self) -> float:
        return float(self._memory.get("per_message", PER_MESSAGE))

    def _folder_expected(self, name: str) -> float:
        known = self._known(name)
        return sum(float(known.get(part, 0.0)) for part in ("before", "list", "after"))

    def _expected(self, step: str) -> float | None:
        """Seconds a whole step should take; None if nothing tells."""
        if step == CHECK:
            folders = self._memory.get("folders") or {}
            return sum(self._folder_expected(f) for f in folders) if folders else None
        if step == SEND:
            return self._total * float(self._memory.get("per_change", PER_CHANGE))
        nothing = 0.0 if self._memory.get("folders") else None
        took = (self._memory.get("steps") or {}).get(step, nothing)
        return None if took is None else float(took)

    # --- what the web UI asks ------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            out: dict[str, Any] = {
                "step": 0,
                "steps": len(self._steps),
                "percent": None,
                "percent_of": "",
                "eta_seconds": None,
                "done": 0,
                "total": 0,
                "downloading": 0,
            }
            if not self._steps:
                return out
            now = self._clock()
            name = self._steps[self._at]
            out["step"] = self._at + 1
            out["done"], out["total"] = self._done, self._total
            later = self._after(name)
            if name == CHECK:
                share, left, rest = self._in_folder(now)
                later += rest
                if f := self._folder:
                    out["downloading"] = f.new
                    out["done"] = f.near + f.arrived if f.new else 0
                    out["total"] = f.far or int(self._known(f.name).get("messages", 0)) or f.near
            else:
                share, left = self._in_step(name, now)
            if name == UPLOAD or self._waiting:
                # An upload ends after a while, done or not, and goes on after
                # the next sync: only the count says something.
                return out
            if not self._first and self._memory.get("folders"):
                out["percent_of"] = "sync"
                if left is None:
                    return out
                # What a part takes beyond its time is waiting, not progress.
                spent = now - self._since + min(0.0, left)
                left = max(0.0, left) + later
                if spent + left > 0:
                    # And a wait longer than it looked must not take it back.
                    self._top = max(self._top, min(spent / (spent + left), 0.99))
                out["percent"], out["eta_seconds"] = int(self._top * 100), round(left)
            elif share is not None and (self._first or name != CHECK):
                out["percent_of"] = "folder" if name == CHECK else "step"
                out["percent"] = int(min(share, 0.99) * 100)
                out["eta_seconds"] = None if left is None else round(max(0.0, left))
            return out

    def _after(self, name: str) -> float:
        """Expected seconds of all that comes after what is running."""
        after = sum(self._expected(s) or 0.0 for s in self._steps[self._at + 1 :])
        if name == CHECK:
            running = self._folder.name if self._folder else None
            after += sum(
                self._folder_expected(f)
                for f in self._memory.get("folders") or {}
                if f not in self._seen and f != running
            )
        return after

    def _in_step(self, name: str, now: float) -> tuple[float | None, float | None]:
        """Share done and seconds left of a step. Less than none are left once
        it should be over: any moment now, but that is no progress."""
        spent, expected = now - self._began, self._expected(name)
        if not self._total:
            return self._by_clock(spent, expected)
        total = max(self._done, self._total)
        if name == LABELS and self._done == total:
            return None, None  # all read; to apply them was never counted
        if self._done:
            return self._done / total, spent / self._done * (total - self._done)
        if expected is None or self._by_clock(spent, expected / total)[1] is None:
            return 0.0, None  # not even the first is done
        return 0.0, expected - spent

    def _in_folder(self, now: float) -> tuple[float | None, float | None, float]:
        """The same for the folder that mbsync is in: of the part that runs, and
        the seconds of the parts after it. A folder has three: mbsync opens it,
        reads its list, and downloads what is new."""
        f = self._folder
        if self._first:
            if f is None or f.pulling is None or not f.new:
                return None, None, 0.0
            if not f.arrived:
                return f.near / f.far, None, 0.0
            pace = (f.arrived_at - f.pulling) / f.arrived
            left = max(0.0, pace * (f.new - f.arrived) - (now - f.arrived_at))
            return (f.near + f.arrived) / f.far, left, 0.0
        if f is None:  # it connects
            return *self._by_clock(now - self._called, 0.0), 0.0
        known = self._known(f.name)
        before, listing, after = (float(known.get(k, 0.0)) for k in ("before", "list", "after"))
        if f.listed is not None:
            new = f.new * self._per_message()
            return *self._by_clock(now - f.listed, after + new), 0.0
        if f.asked is None or not known:
            return *self._by_clock(now - f.began, before), listing + after
        spent, read, size = now - f.asked, self._read(), known.get("bytes")
        if read is None or f.base is None or read <= f.base or not size:
            return *self._by_clock(spent, listing), after
        share = (read - f.base) / size
        if share > LONGER:
            return 0.99, None, after
        share = min(0.99, share)
        by_pace, by_last = spent * (1 - share) / share, listing * (1 - share)
        trust = min(1.0, share / TELLING)
        return share, trust * by_pace + (1 - trust) * by_last, after

    @staticmethod
    def _by_clock(spent: float, expected: float | None) -> tuple[float | None, float | None]:
        if expected is None:
            return None, None
        if spent > max(expected * OVERDUE, expected + HOLD):
            return 0.99, None
        return (min(0.99, spent / expected) if expected else 0.0), expected - spent
