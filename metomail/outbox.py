"""Messages on their way to a mail server, as files.

``accounts/<id>/outbox/<name>.eml`` waits for its queued change (a Sent copy,
an imported message). What the server refuses for good goes to
``outbox/failed``, and what is there when the account is removed to
``<data>/unfiled``: no other copy may exist, so neither is ever deleted.

Both are Maildir trees (``Work/cur/<name>:2,FS``), which keep the folder, the
flags and the arrival date, so ``metomail import`` takes them back as they
were.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

from metomail.localstore import flags_from_imap
from metomail.mbsync import local_folder

if TYPE_CHECKING:
    from metomail.accounts import Account

log = logging.getLogger("metomail.outbox")

_QUEUE = "queue.json"


def unfiled(outbox: Path) -> list[Path]:
    """Every message the server refused."""
    return sorted(p for p in (outbox / "failed").rglob("*") if p.is_file())


def _stem(payload: dict[str, Any]) -> str:
    """The name to keep a message under. An imported one is named by its
    digest: tried again and refused again, it stays one file."""
    record = payload.get("imported")
    if record:
        return "import-" + str(record[0]).rpartition(":")[2]
    return str(payload.get("file", "")).removesuffix(".eml")


def _folder(account: Account | None, payload: dict[str, Any]) -> str:
    dest = str(payload.get("dest") or "INBOX")
    parts = (local_folder(account, dest) if account else dest).split("/")
    safe = [p.lstrip(".") or "_" for p in parts if p not in ("", "cur", "new", "tmp")]
    return "/".join(safe) or "INBOX"


def _tree(into: Path) -> None:
    """Make a Maildir tree. Its INBOX, though empty, shows where the folder
    names begin when it is imported."""
    for sub in ("cur", "new"):
        (into / "INBOX" / sub).mkdir(parents=True, exist_ok=True, mode=0o700)


def keep(path: Path, payload: dict[str, Any], account: Account | None, into: Path) -> Path:
    """Move a waiting message's file into the Maildir tree ``into``."""
    _tree(into)
    directory = into / _folder(account, payload) / "cur"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    flags = flags_from_imap(str(payload.get("flags", "")))
    kept = directory / f"{_stem(payload) or path.stem}:2,{flags}"
    os.replace(path, kept)
    if payload.get("date"):
        os.utime(kept, (payload["date"], payload["date"]))
    return kept


def filed(outbox: Path, payload: dict[str, Any], account: Account) -> None:
    """The server took a message: drop the copy kept when it refused it before."""
    directory = outbox / "failed" / _folder(account, payload) / "cur"
    if directory.is_dir():
        for path in directory.glob(f"{_stem(payload)}:2,*"):
            path.unlink(missing_ok=True)


def write_queue(outbox: Path, payloads: list[dict[str, Any]]) -> None:
    """Note beside the waiting files where each belongs, before the queue that
    says so is deleted."""
    if payloads and outbox.is_dir():
        tmp = outbox / f"{_QUEUE}.tmp"
        tmp.write_text(json.dumps(payloads))
        os.replace(tmp, outbox / _QUEUE)


def _read_queue(outbox: Path) -> dict[str, dict[str, Any]]:
    try:
        payloads = json.loads((outbox / _QUEUE).read_text())
        return {str(p["file"]): p for p in payloads if p.get("file")}
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        return {}


def tidy(outbox: Path) -> None:
    """Bring what a version before 1.5 kept, flat files, into the tree."""
    for path in (outbox / "failed").glob("*.eml"):
        keep(path, {"file": path.name, "dest": "Sent", "flags": "(\\Seen)"}, None, path.parent)


def empty_into(outbox: Path, account: Account | None, into: Path) -> int:
    """Move all of an outbox to ``into``, which is made if there is anything.
    Its sync may be uploading still: a file that goes meanwhile was filed."""
    tidy(outbox)
    waiting = _read_queue(outbox)
    moved = 0
    into.parent.mkdir(exist_ok=True, mode=0o700)
    for path in sorted(outbox.glob("*.eml")):
        with contextlib.suppress(FileNotFoundError):
            keep(path, waiting.get(path.name, {"file": path.name}), account, into)
            moved += 1
    for path in unfiled(outbox):
        _tree(into)
        target = into / path.relative_to(outbox / "failed")
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.replace(path, target)
        moved += 1
    (outbox / _QUEUE).unlink(missing_ok=True)
    if moved:
        log.warning("Kept %d messages that never reached the server in %s", moved, into)
    return moved
