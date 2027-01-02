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

import base64
import codecs
import contextlib
import hashlib
import json
import logging
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterable, Iterator, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import quote

log = logging.getLogger("metomail.notmuch")

_THREAD_ID_RE = re.compile(r"^[0-9a-f]{16}$")
MAX_MESSAGE_ID_LENGTH = 512
MAX_TAG_LENGTH = 128
# notmuch keeps a Message-ID of up to this many bytes. A longer one it replaces
# by RENAMED and the SHA-1 of the id with the NUL that ends it in C, and a
# missing one by RENAMED and the SHA-1 of the file (measured, 0.38.3 and 0.39).
KEPT_ID_BYTES = 189
RENAMED = "notmuch-sha1-"
NOTHING = 'id:""'  # the query no message matches; an empty one matches all
_NO_QUERY_RE = re.compile("[\r\n\0\ud800-\udfff]")
_WORD_RE = re.compile(rb"=\?([^?]*)\?([bBqQ])\?")  # an encoded word begins
_MSGID_RE = re.compile(
    rb"^Message-ID[ \t]*:[ \t]*(.*(?:\r?\n[ \t].*)*)", re.IGNORECASE | re.MULTILINE
)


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
        or _NO_QUERY_RE.search(message_id)
    ):
        raise ValueError("Invalid message id")
    return message_id


def can_name(message_id: str) -> bool:
    """Whether a query can name this message. A sender can see to it that none
    can: a line break in an encoded word is one in the id that notmuch keeps."""
    try:
        validate_message_id(message_id)
    except ValueError:
        return False
    return True


def message_id_in(header: bytes) -> str | None:
    """A header's Message-ID as notmuch reads it (its lib/message-id.c): inside <>,
    else the bare value. Empty if no query can name it."""
    m = _MSGID_RE.search(header)
    if not m:
        return None
    raw = m.group(1).partition(b"\0")[0]  # it ends at a NUL, as in C
    value = _decoded(re.sub(rb"[\r\n]", b"", raw)).strip(" \t")
    rest = _past_comments(value).partition("<")[2]  # whatever text comes before it
    inner, closed, _ = _past_comments(rest).partition(">")  # an unclosed <id counts as well
    if len(inner.encode("utf-8", "replace")) > len(closed):  # "<x>" is none
        value = re.sub(r"[ \t](.?)", r"\1", inner)  # of two blanks it drops one
    elif not value:
        return None
    return "" if _NO_QUERY_RE.search(value) else value


def _decoded(value: bytes) -> str:
    """A header value with its encoded words decoded as notmuch's GMime does it.
    Python's decode_header gives up on all of a header for one odd word, and
    needs quadratic time."""
    parts: list[tuple[str, list[bytes]]] = []  # (charset and encoding or nothing, text)
    done = at = 0
    while (at := value.find(b"=?", at)) >= 0:
        word = _WORD_RE.match(value, at)
        if not word:
            at = value.find(b"?", at + 2)  # what looks like its charset is passed over
            if at < 0:
                break
            continue
        end = value.find(b"?=", word.end())
        if end < 0:
            break
        charset = word[1].partition(b"*")[0]
        if charset:
            between = value[done:at]
            if not parts or between.strip(b" \t"):
                parts.append(("", [between]))
            kind = f"{charset.decode('latin-1')}?{word[2].decode()}".lower()
            if parts[-1][0] != kind:
                parts.append((kind, []))
            parts[-1][1].append(value[word.end() : end])  # a character can go on in the next
            done = end + 2
        at = end + 2
    parts.append(("", [value[done:]]))
    return "".join(_decoded_word(kind, b"".join(texts)) for kind, texts in parts)


def _decoded_word(kind: str, text: bytes) -> str:
    if not kind:
        return "".join(map(_plain, re.split(rb"(?<=[ \t])|(?==\?)", text)))
    charset, _, encoding = kind.rpartition("?")
    if encoding == "b":
        raw = bytearray()
        for group in re.findall(rb"(?s).{4}", re.sub(rb"[^A-Za-z0-9+/=]", b"", text)):
            with contextlib.suppress(ValueError):
                raw += base64.b64decode(group)
        text = bytes(raw)
    else:
        text = re.sub(
            rb"=([0-9A-Fa-f]{2})", lambda m: bytes.fromhex(m[1].decode()), text.replace(b"_", b" ")
        )
    try:
        codec = codecs.lookup(charset)
        if "escape" in codec.name:
            raise LookupError  # Python's own, no charsets
        decoded = text.decode(codec.name, _EACH_BYTE).replace("\0", "?")
        return decoded.encode("utf-8", "replace").decode("utf-8")  # UTF-7 can hold half a character
    except (LookupError, ValueError):
        return _plain(text.partition(b"\0")[0])


def _plain(text: bytes) -> str:
    """A word of no known charset: Latin-1 if it is not UTF-8."""
    try:
        return text.decode("utf-8")
    except UnicodeDecodeError:
        return text.decode("latin-1")


_EACH_BYTE = "metomail.each-byte"
codecs.register_error(
    _EACH_BYTE,
    lambda e: ("?" * (e.end - e.start), e.end),
)


def _past_comments(value: str) -> str:
    """A header value from its first character that is no blank or (comment)."""
    i, depth = 0, 0
    while i < len(value) and (depth or value[i] in " \t\n\v\f\r("):
        if value[i] == "\\" and depth:
            i += 1
        elif value[i] in "()":
            depth += 1 if value[i] == "(" else -1
        i += 1
    return value[i:]


def stored_id(message_id: str) -> str:
    """The id notmuch has for a message with this Message-ID."""
    raw = message_id.encode("utf-8", "replace")
    if len(raw) <= KEPT_ID_BYTES:
        return message_id
    return RENAMED + hashlib.sha1(raw + b"\0", usedforsecurity=False).hexdigest()


def id_of_file(path: str | Path) -> str | None:
    """The id notmuch has for the message in this file; None if it is unreadable,
    or if no query can name it."""
    try:
        with open(path, "rb") as f:
            header = bytearray()
            for line in f:
                if not line.strip(b"\r\n"):
                    break
                header += line
            mid = message_id_in(bytes(header))
            if mid is not None:
                return stored_id(mid) or None
            f.seek(0)
            return RENAMED + hashlib.file_digest(f, _sha1).hexdigest()
    except OSError:
        return None


def _sha1() -> Any:
    return hashlib.sha1(usedforsecurity=False)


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


def ids_query(message_ids: Iterable[str]) -> str:
    """A query for all of these messages that one can name."""
    return " or ".join(id_query(m) for m in message_ids if can_name(m)) or NOTHING


def tag_query(tag: str) -> str:
    return f'tag:"{escape_phrase(validate_tag(tag))}"'


def folder_query(folder: str) -> str:
    return f'folder:"{escape_phrase(folder)}"'


def encode_batch_tag(tag: str) -> str:
    return quote(validate_tag(tag), safe="")


@contextlib.contextmanager
def _for_a_program(content: bytes) -> Iterator[tuple[str, tuple[int, ...]]]:
    """A file's name, and what the program that reads it has to be passed. On
    Linux it needs no room on the disk: one can search when that is full."""
    if sys.platform == "linux":
        with os.fdopen(os.memfd_create("metomail"), "wb") as file:
            file.write(content)
            file.flush()
            yield f"/proc/self/fd/{file.fileno()}", (file.fileno(),)
    else:
        with tempfile.NamedTemporaryFile() as file:
            file.write(content)
            file.flush()
            yield file.name, ()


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

    # Linux takes 128 KiB for one argument of a program. A search that many
    # attached documents match names their messages, and is longer.
    _LONGEST = 100_000

    @contextlib.contextmanager
    def _shortened(
        self, args: tuple[str, ...]
    ) -> Iterator[tuple[tuple[str, ...], dict[str, str], tuple[int, ...]]]:
        """Arguments, environment and open files for a call. A query that is
        too long goes as a named one, in a copy of the config file."""
        if not args or len(args[-1].encode("utf-8", "surrogateescape")) <= self._LONGEST:
            yield args, self._env(), ()
            return
        if "\n" in args[-1] or "\r" in args[-1]:
            raise ValueError("Query contains a line break")
        config = self.config_path.read_text()
        query = args[-1].replace("\\", "\\\\")
        with _for_a_program(f"{config}\n[query]\nlong={query}\n".encode()) as (path, files):
            yield (*args[:-1], "query:long"), {**self._env(), "NOTMUCH_CONFIG": path}, files

    def run(
        self,
        *args: str,
        stdin: bytes | None = None,
        timeout: int | None = None,
        check: bool = False,
        ok_codes: tuple[int, ...] = (0,),
    ) -> bytes:
        with self._shortened(args) as (short, env, files):
            return self._run(short, env, files, stdin, timeout, check, ok_codes)

    def _run(
        self,
        args: tuple[str, ...],
        env: dict[str, str],
        files: tuple[int, ...],
        stdin: bytes | None,
        timeout: int | None,
        check: bool,
        ok_codes: tuple[int, ...],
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
                    env=env,
                    pass_fds=files,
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
        if proc.returncode < 0:  # as when memory is short: half an answer is none
            raise NotmuchError(f"notmuch {args[0]} was ended by signal {-proc.returncode}")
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
            found = current_file(Path(name), self.mail_dir) if name else None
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
            self.run("reindex", "--", ids_query(message_ids[i : i + 200]), check=True)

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


def current_file(path: Path, mail_dir: Path) -> Path | None:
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
            current = current_file(path, mail_dir)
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
