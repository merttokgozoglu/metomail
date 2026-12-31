"""A small, careful wrapper around the notmuch command line.

Every call is list-argv (no shell) with ``--`` before the query, and every
value that reaches a query is either validated or escaped:

* thread ids are 16 hex digits and are checked;
* message ids may contain almost anything, so they are quoted with notmuch's
  own escape (a doubled quote) and only CR/LF are refused, because the batch
  interfaces are line-oriented;
* tag changes always go through ``notmuch tag --batch`` on stdin with the tag
  names percent-encoded, so no tag name ever becomes a command-line option.

One instance is bound to one notmuch database (one account) through the
``NOTMUCH_CONFIG`` environment variable of each child process.
"""

from __future__ import annotations

import json
import logging
import os
import re
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import quote

log = logging.getLogger("metomail.notmuch")

_THREAD_ID_RE = re.compile(r"^[0-9a-f]{16}$")
MAX_MESSAGE_ID_LENGTH = 512
MAX_TAG_LENGTH = 128


class NotmuchError(RuntimeError):
    pass


def validate_thread_id(thread_id: str) -> str:
    if not isinstance(thread_id, str) or not _THREAD_ID_RE.match(thread_id):
        raise ValueError("Invalid thread id")
    return thread_id


def validate_message_id(message_id: str) -> str:
    if (
        not isinstance(message_id, str)
        or not message_id
        or len(message_id) > MAX_MESSAGE_ID_LENGTH
        or any(c in message_id for c in "\r\n\0")
    ):
        raise ValueError("Invalid message id")
    return message_id


def validate_tag(tag: str) -> str:
    """Tags may be any printable text, including spaces and non-Latin
    letters, but not control characters or surrounding whitespace."""
    if (
        not isinstance(tag, str)
        or not tag
        or len(tag) > MAX_TAG_LENGTH
        or tag != tag.strip()
        or any(ord(c) < 32 or ord(c) == 127 for c in tag)
    ):
        raise ValueError(f"Invalid tag name: {tag!r}")
    return tag


def escape_phrase(value: str) -> str:
    """Escape a value for use inside a double-quoted notmuch term."""
    return value.replace('"', '""')


def id_query(message_id: str) -> str:
    return f'id:"{escape_phrase(validate_message_id(message_id))}"'


def tag_query(tag: str) -> str:
    return f'tag:"{escape_phrase(validate_tag(tag))}"'


def folder_query(folder: str) -> str:
    return f'folder:"{escape_phrase(folder)}"'


def encode_batch_tag(tag: str) -> str:
    return quote(validate_tag(tag), safe="")


class Notmuch:
    def __init__(self, config_path: Path, mail_dir: Path, timeout: int = 60):
        self.config_path = config_path
        self.mail_dir = mail_dir
        self.timeout = timeout

    def _env(self) -> dict[str, str]:
        env = dict(os.environ)
        env["NOTMUCH_CONFIG"] = str(self.config_path)
        return env

    # Xapian allows one writer at a time and does not wait for the lock, so a
    # tag change made while `notmuch new` is indexing fails at once. Writers
    # retry briefly instead of surfacing that as an error.
    _WRITERS = ("tag", "new", "insert", "reindex")
    _LOCK_RETRIES = 40
    # A read during which the index changes twice ends with half an answer:
    # notmuch aborts, or says one of these ("Internal error: Thread seed message
    # 7 does not exist"). Reading again gets a whole one.
    _OVERTAKEN = re.compile(rb"DatabaseModified|revision being read|Internal error:")
    _READ_RETRIES = 10

    def run(
        self,
        *args: str,
        stdin: bytes | None = None,
        timeout: int | None = None,
        check: bool = False,
        ok_codes: tuple[int, ...] = (0,),
    ) -> bytes:
        writes = bool(args) and args[0] in self._WRITERS
        attempts = self._LOCK_RETRIES if writes else self._READ_RETRIES
        for attempt in range(attempts):
            try:
                proc = subprocess.run(
                    ["notmuch", *args],
                    input=stdin,
                    capture_output=True,
                    timeout=timeout or self.timeout,
                    env=self._env(),
                )
            except subprocess.TimeoutExpired as exc:
                raise NotmuchError(f"notmuch {args[0]} timed out") from exc
            except FileNotFoundError as exc:
                raise NotmuchError("notmuch is not installed") from exc
            if proc.returncode == 0 or attempt == attempts - 1:
                break
            if writes:
                again = b"lock" in proc.stderr.lower()
            else:
                aborted = proc.returncode == -signal.SIGABRT
                again = aborted or bool(self._OVERTAKEN.search(proc.stderr))
            if not again:
                break
            time.sleep(0.25 if writes else 0.05)
        if proc.returncode not in ok_codes:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            if check:
                raise NotmuchError(f"notmuch {args[0]} failed: {err[:300]}")
            if err:
                log.warning("notmuch %s exited %d: %s", args[0], proc.returncode, err[:300])
        return proc.stdout

    def text(self, *args: str, **kw: Any) -> str:
        return self.run(*args, **kw).decode("utf-8", errors="replace")

    def json(self, *args: str, **kw: Any) -> Any:
        # notmuch copies a text part with no declared charset into its JSON
        # byte for byte: one Latin-1 attachment made json.loads refuse the
        # whole thread (and the snippets of every thread on its page).
        out = self.run(*args, **kw).decode("utf-8", errors="replace")
        if not out.strip():
            return []
        try:
            return json.loads(out)
        except json.JSONDecodeError as exc:
            raise NotmuchError(f"notmuch {args[0]} returned invalid JSON") from exc
        except RecursionError:
            return _loads_deep(out, args[0])

    # --- database ---------------------------------------------------------

    @property
    def initialized(self) -> bool:
        return (self.mail_dir / ".notmuch").is_dir()

    def new(self, timeout: int = 3600, files_moving: bool = False) -> str:
        """Index new and moved files. ``files_moving``: something (mbsync) is
        renaming files meanwhile, and exit 75 (a file vanished mid-scan) is
        not a failure: the rest was indexed, and the next run sees the file."""
        ok = (0, 75) if files_moving else (0,)
        return self.text("new", "--quiet", timeout=timeout, check=True, ok_codes=ok)

    # --- reading ----------------------------------------------------------

    @staticmethod
    def _exclude(include_excluded: bool) -> str:
        return "--exclude=false" if include_excluded else "--exclude=true"

    def search_threads(
        self, query: str, offset: int = 0, limit: int = 50, include_excluded: bool = False
    ) -> list[dict[str, Any]]:
        data = self.json(
            "search",
            "--format=json",
            "--output=summary",
            self._exclude(include_excluded),
            f"--offset={offset}",
            f"--limit={limit}",
            "--",
            query,
        )
        return data if isinstance(data, list) else []

    def search_messages(
        self, query: str, offset: int = 0, limit: int = 50, include_excluded: bool = False
    ) -> list[str]:
        data = self.json(
            "search",
            "--format=json",
            "--output=messages",
            self._exclude(include_excluded),
            f"--offset={offset}",
            f"--limit={limit}",
            "--",
            query,
        )
        return [str(m) for m in data] if isinstance(data, list) else []

    def search_files(
        self,
        query: str,
        limit: int | None = None,
        include_excluded: bool = True,
        check: bool = False,
    ) -> list[str]:
        args = ["search", "--output=files", self._exclude(include_excluded)]
        if limit:
            args.append(f"--limit={limit}")
        return [line for line in self.text(*args, "--", query, check=check).splitlines() if line]

    def count(self, query: str, threads: bool = False, include_excluded: bool = False) -> int:
        args = ["count", self._exclude(include_excluded)]
        if threads:
            args.append("--output=threads")
        out = self.text(*args, "--", query).strip()
        return int(out) if out.isdigit() else 0

    def count_batch(self, queries: list[str], include_excluded: bool = True) -> list[int]:
        """Count many queries in one process (one query per line)."""
        if not queries:
            return []
        if any("\n" in q or "\r" in q for q in queries):
            raise ValueError("Query contains a line break")
        out = self.text(
            "count",
            "--batch",
            self._exclude(include_excluded),
            stdin=("\n".join(queries) + "\n").encode(),
        )
        lines = out.splitlines()
        if len(lines) != len(queries):
            log.warning(
                "count --batch returned %d lines for %d queries; counting one by one",
                len(lines),
                len(queries),
            )
            return [self.count(q, include_excluded=include_excluded) for q in queries]
        return [int(x) if x.strip().isdigit() else 0 for x in lines]

    def show(
        self, query: str, entire_thread: bool = True, body: bool = True, include_html: bool = True
    ) -> list[dict[str, Any]]:
        args = [
            "show",
            "--format=json",
            "--exclude=false",
            f"--entire-thread={'true' if entire_thread else 'false'}",
            f"--body={'true' if body else 'false'}",
        ]
        if include_html:
            args.append("--include-html")
        return flatten(self.json(*args, "--", query))

    def raw(self, message_id: str) -> bytes:
        query = id_query(message_id)
        out = self.run("show", "--format=raw", "--exclude=false", "--", query)
        if out.strip():
            return out
        # Marking a message read renames its file (synchronize_flags), and so
        # does mbsync when another client changes a flag. A read in that
        # window found the old name gone, and the reading pane showed no
        # attachments on the first open of an unread message. The file is
        # still there under its new flags.
        for name in self.text("search", "--output=files", "--exclude=false", "--", query).split(
            "\n"
        ):
            found = _current_file(Path(name), self.mail_dir) if name else None
            if found is not None:
                return found.read_bytes()
        return out

    def tags(self, query: str = "*") -> list[str]:
        return [
            t
            for t in self.text(
                "search", "--output=tags", "--exclude=false", "--", query
            ).splitlines()
            if t
        ]

    # --- writing ----------------------------------------------------------

    def reindex(self, message_ids: list[str]) -> None:
        """Read these messages' files again: lists show the subject and sender
        of the file that was indexed first, although it may be gone."""
        for i in range(0, len(message_ids), 200):
            query = " or ".join(id_query(m) for m in message_ids[i : i + 200])
            self.run("reindex", "--", query, check=True)

    def tag(self, query: str, add: Sequence[str] = (), remove: Sequence[str] = ()) -> None:
        self.tag_batch([(list(add), list(remove), query)])

    def tag_batch(self, ops: list[tuple[list[str], list[str], str]]) -> None:
        lines = []
        for add, remove, query in ops:
            if "\n" in query or "\r" in query:
                raise ValueError("Query contains a line break")
            changes = [f"+{encode_batch_tag(t)}" for t in add]
            changes += [f"-{encode_batch_tag(t)}" for t in remove]
            if changes:
                lines.append(" ".join(changes) + " -- " + query)
        if lines:
            self.run("tag", "--batch", stdin=("\n".join(lines) + "\n").encode(), check=True)


def _current_file(path: Path, mail_dir: Path) -> Path | None:
    """``path`` or, renamed since it was indexed, the same Maildir message
    under other flags: same unique name, in ``cur`` or ``new``."""
    try:
        root = mail_dir.resolve()
        folder = path.parent.resolve()
        if not folder.is_relative_to(root) or folder.name not in ("cur", "new"):
            return None
        if path.is_file():
            return path
        unique = path.name.split(":2,")[0]
        for where in (folder.parent / "cur", folder.parent / "new"):
            for entry in os.scandir(where) if where.is_dir() else ():
                if entry.is_file() and (
                    entry.name == unique or entry.name.startswith(unique + ":2,")
                ):
                    return Path(entry.path)
    except OSError:
        return None
    return None


def read_indexed(path: Path, mail_dir: Path) -> bytes | None:
    """A file of the index; read or starred since it was indexed, it has
    another name by now."""
    for _ in range(3):  # and yet another while we look
        try:
            return path.read_bytes()
        except FileNotFoundError:
            current = _current_file(path, mail_dir)
            if current is None:
                return None
            path = current
        except OSError:
            return None
    return None


_DEEP = threading.Lock()
DEEP_JSON_LIMIT = 10_000


def _loads_deep(text: str | bytes, command: str) -> Any:
    """JSON nested deeper than the recursion limit, within a bound.

    Before Python 3.12 the json decoder stops at the recursion limit (1,000):
    notmuch's output for a 600-message reply chain or deeply nested MIME, both
    a sender's to make, went past it (CI on 3.11). Beyond the bound it is an
    error, never a crash.
    """
    with _DEEP:
        previous = sys.getrecursionlimit()
        sys.setrecursionlimit(max(previous, DEEP_JSON_LIMIT))
        try:
            return json.loads(text)
        except RecursionError as exc:
            raise NotmuchError(f"notmuch {command} output is nested too deeply to read") from exc
        finally:
            sys.setrecursionlimit(previous)


def flatten(tree: Any) -> list[dict[str, Any]]:
    """Flatten notmuch show's nested thread structure into message order.

    Iterative: a sender who keeps replying can nest a thread deeper than
    Python's recursion limit (a 600-message chain did, robustness audit).
    """
    out: list[dict[str, Any]] = []
    stack = [tree]
    while stack:
        node = stack.pop()
        if isinstance(node, dict) and "id" in node:
            out.append(node)
        elif isinstance(node, list):
            stack.extend(reversed(node))
    return out


def parts_in_order(parts: Any) -> Iterator[dict[str, Any]]:
    """Every MIME part notmuch show lists, depth first, without recursion."""
    stack = list(reversed(parts)) if isinstance(parts, list) else []
    while stack:
        part = stack.pop()
        if not isinstance(part, dict):
            continue
        yield part
        content = part.get("content")
        if str(part.get("content-type", "")).startswith("multipart/") and isinstance(content, list):
            stack.extend(reversed(content))
