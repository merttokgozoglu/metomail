"""Application state in one SQLite file.

Mail lives in Maildir and its index in notmuch; this file holds everything
else the application decides for itself: the login password hash, sessions,
accounts, per-label display settings, preferences, agent tokens and the queue
of changes waiting to be pushed to IMAP servers.

SQLite rather than a directory of JSON files because every write here must be
atomic, and a half-written settings file is how a mail client loses its
accounts. One connection guarded by a lock is plenty for a single-user server.
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    csrf_token TEXT NOT NULL,
    created    REAL NOT NULL,
    expires    REAL NOT NULL,
    pw_epoch   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS accounts (
    id       TEXT PRIMARY KEY,
    position INTEGER NOT NULL,
    data     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS label_settings (
    account            TEXT NOT NULL,
    tag                TEXT NOT NULL,
    list_visibility    TEXT NOT NULL DEFAULT 'show',
    message_visibility TEXT NOT NULL DEFAULT 'show',
    PRIMARY KEY (account, tag)
);
CREATE TABLE IF NOT EXISTS pending_ops (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    account    TEXT NOT NULL,
    op         TEXT NOT NULL,
    payload    TEXT NOT NULL,
    created    REAL NOT NULL,
    attempts   INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    tried      REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS pending_ops_account ON pending_ops (account, id);
-- Imported messages wait in a lane of their own, behind the user's changes.
CREATE INDEX IF NOT EXISTS pending_ops_lane ON pending_ops (account, (op = 'import'), id);
-- Messages imported into an account (metomail.importer), by a digest of their
-- bytes and the source folder they were in, so importing the same export or
-- backup again adds nothing, and mail deleted after an import does not come
-- back with the next one. "content" is a digest of what makes them the same
-- mail (importer.content_of), also when another program wrote them.
CREATE TABLE IF NOT EXISTS imported_messages (
    account TEXT NOT NULL,
    digest  TEXT NOT NULL,
    folder  TEXT NOT NULL,
    content TEXT NOT NULL,
    created REAL NOT NULL,
    uploaded REAL NOT NULL DEFAULT 0,
    dest    TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (account, digest, folder)
);
CREATE INDEX IF NOT EXISTS imported_content ON imported_messages (account, content);
CREATE TABLE IF NOT EXISTS agent_tokens (
    id         TEXT PRIMARY KEY,
    name       TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    prefix     TEXT NOT NULL,
    scopes     TEXT NOT NULL,
    created    REAL NOT NULL,
    expires    REAL,
    last_used  REAL
);
"""


# Which queued changes to read: all, imported messages only, or all but those.
# Written as in the index pending_ops_lane, which makes SQLite use it.
_LANE: dict[bool | None, str] = {
    None: "",
    True: "AND (op = 'import') = 1 ",
    False: "AND (op = 'import') = 0 ",
}


class Store:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.executescript(_SCHEMA)
        if "tried" not in {r["name"] for r in self.query("PRAGMA table_info(pending_ops)")}:
            # Since 1.5: when a change was last tried.
            with contextlib.suppress(sqlite3.OperationalError):  # another process was first
                self.execute("ALTER TABLE pending_ops ADD COLUMN tried REAL NOT NULL DEFAULT 0")
        if self.get_meta("schema_version") is None:
            self.set_meta("schema_version", str(SCHEMA_VERSION))
        path.chmod(0o600)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    def query(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return list(self._conn.execute(sql, params))

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        with self._lock:
            cur = self._conn.execute(sql, params)
            return cur.lastrowid or cur.rowcount

    # --- key/value -------------------------------------------------------

    def get_meta(self, key: str) -> str | None:
        rows = self.query("SELECT value FROM meta WHERE key = ?", (key,))
        return rows[0]["value"] if rows else None

    def set_meta(self, key: str, value: str) -> None:
        self.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def delete_meta(self, key: str) -> None:
        self.execute("DELETE FROM meta WHERE key = ?", (key,))

    def get_json(self, key: str, default: Any) -> Any:
        raw = self.get_meta(key)
        if raw is None:
            return default
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return default

    def set_json(self, key: str, value: Any) -> None:
        self.set_meta(key, json.dumps(value, separators=(",", ":"), sort_keys=True))

    # --- pending server operations ----------------------------------------

    def enqueue_op(self, account: str, op: str, payload: dict[str, Any]) -> int:
        return self.execute(
            "INSERT INTO pending_ops (account, op, payload, created) VALUES (?, ?, ?, ?)",
            (account, op, json.dumps(payload), time.time()),
        )

    def pending_ops(
        self, account: str, limit: int = 500, after: int = 0, imports: bool | None = None
    ) -> list[dict[str, Any]]:
        """Queued changes in order: all of them, or only imported messages
        waiting for upload (``imports=True``), or all but those."""
        rows = self.query(
            "SELECT id, op, payload, attempts FROM pending_ops "  # noqa: S608 (constants)
            "WHERE account = ? AND id > ? " + _LANE[imports] + "ORDER BY id LIMIT ?",
            (account, after, limit),
        )
        return [
            {
                "id": r["id"],
                "op": r["op"],
                "payload": json.loads(r["payload"]),
                "attempts": r["attempts"],
            }
            for r in rows
        ]

    def count_pending_ops(self, account: str, imports: bool | None = None) -> int:
        rows = self.query(
            "SELECT COUNT(*) AS n FROM pending_ops WHERE account = ? "  # noqa: S608 (constants)
            + _LANE[imports],
            (account,),
        )
        return int(rows[0]["n"])

    def last_op(self, account: str) -> int:
        """The id of the change queued last; one queued after it has a higher one."""
        rows = self.query("SELECT MAX(id) AS id FROM pending_ops WHERE account = ?", (account,))
        return int(rows[0]["id"] or 0)

    def next_import(self, account: str, before: float) -> dict[str, Any] | None:
        """The next imported message to upload: one not tried yet, in order,
        else the one that failed longest ago, if that was ``before``."""
        for rule, order in (("tried = 0", "id"), ("tried > 0 AND tried < ?", "tried")):
            rows = self.query(
                "SELECT id, op, payload, attempts, tried FROM pending_ops "  # noqa: S608 (constants)
                f"WHERE account = ? AND (op = 'import') = 1 AND {rule} ORDER BY {order} LIMIT 1",
                (account, before) if "?" in rule else (account,),
            )
            for r in rows:
                return {**dict(r), "payload": json.loads(r["payload"])}
        return None

    def start_op(self, op_id: int) -> None:
        self.execute("UPDATE pending_ops SET tried = ? WHERE id = ?", (time.time(), op_id))

    def restart_op(self, op_id: int) -> None:
        """As if it had never been tried."""
        self.execute("UPDATE pending_ops SET tried = 0 WHERE id = ?", (op_id,))

    def note_op(self, op_id: int, error: str) -> None:
        """Why a change waits, without counting an attempt against it."""
        self.execute("UPDATE pending_ops SET last_error = ? WHERE id = ?", (error[:500], op_id))

    def contents_on_their_way(self, account: str, fetched: float) -> set[str]:
        """The contents (importer.content_of) of imported mail that waits for
        upload, or went up after ``fetched``, when mail last came down."""
        # From the queue to the records, never the other way: with both sides
        # in the thousands that took minutes, and everything else waited.
        rows = self.query(
            "SELECT content FROM imported_messages WHERE account = ? AND (uploaded > 0 AND "
            "uploaded >= ? OR digest IN (SELECT json_extract(payload, '$.imported[0]') "
            "FROM pending_ops WHERE account = ? AND (op = 'import') = 1))",
            (account, fetched, account),
        )
        return {r["content"] for r in rows}

    def contents_out_of_sight(self, account: str, parted: dict[str, float]) -> set[str]:
        """The contents of imported mail that went up to a folder after it had
        parted from the server's: nothing comes down from there."""
        rows = self.query(
            "SELECT content FROM imported_messages WHERE account = ? AND uploaded > 0 AND "
            "EXISTS (SELECT 1 FROM json_each(?) WHERE key = dest AND uploaded >= value)",
            (account, json.dumps(parted)),
        )
        return {r["content"] for r in rows}

    def contents_sent(self, account: str, contents: list[str]) -> set[str]:
        """Those of ``contents`` that an import ever uploaded, to this server or
        the one before."""
        rows = self.query(
            "SELECT content FROM imported_messages WHERE account = ? AND dest != '' "
            "AND content IN (SELECT value FROM json_each(?))",
            (account, json.dumps(contents)),
        )
        return {r["content"] for r in rows}

    def imported_beside(
        self, account: str, imported: list[str], content: str
    ) -> dict[tuple[str, str], bool]:
        """The other imported messages with this content, and whether they went
        to the server; ``imported`` is the digest and source folder of this one."""
        rows = self.query(
            "SELECT digest, folder, uploaded FROM imported_messages WHERE account = ? "
            "AND content = ? AND NOT (digest = ? AND folder = ?)",
            (account, content, *imported),
        )
        return {(r["digest"], r["folder"]): r["uploaded"] > 0 for r in rows}

    def imports_tried(self, account: str) -> set[tuple[str, str]]:
        """The digests and source folders of the imported messages that wait
        for upload although it was tried."""
        rows = self.query(
            "SELECT json_extract(payload, '$.imported[0]') AS digest, "
            "json_extract(payload, '$.imported[1]') AS folder FROM pending_ops "
            "WHERE account = ? AND (op = 'import') = 1 AND tried > 0",
            (account,),
        )
        return {(r["digest"], r["folder"]) for r in rows}

    def mark_uploaded(self, account: str, digest: str, folder: str, dest: str) -> None:
        self.execute(
            "UPDATE imported_messages SET uploaded = ?, dest = ? "
            "WHERE account = ? AND digest = ? AND folder = ?",
            (time.time(), dest, account, digest, folder),
        )

    def forget_uploads(self, account: str) -> None:
        """When they went up says nothing any more: the account was added anew."""
        self.execute("UPDATE imported_messages SET uploaded = 0 WHERE account = ?", (account,))

    def clear_import_errors(self, account: str) -> None:
        """The server takes imports again: what it said before is history."""
        self.execute(
            "UPDATE pending_ops SET last_error = NULL WHERE account = ? AND (op = 'import') = 1 "
            "AND attempts = 0",
            (account,),
        )

    def import_error(self, account: str) -> str:
        """Why the imported message tried last is still waiting, or ''."""
        rows = self.query(
            "SELECT last_error FROM pending_ops WHERE account = ? AND (op = 'import') = 1 "
            "AND tried > 0 AND last_error IS NOT NULL ORDER BY tried DESC LIMIT 1",
            (account,),
        )
        return str(rows[0]["last_error"]) if rows else ""

    def finish_op(self, op_id: int) -> None:
        self.execute("DELETE FROM pending_ops WHERE id = ?", (op_id,))

    def fail_op(self, op_id: int, error: str) -> None:
        self.execute(
            "UPDATE pending_ops SET attempts = attempts + 1, last_error = ? WHERE id = ?",
            (error[:500], op_id),
        )

    # --- imported messages ----------------------------------------------------

    def imported(self, account: str, digests: list[str]) -> dict[str, set[str]]:
        """Which of ``digests`` were imported into ``account`` before, and the
        source folders they were imported from."""
        return self._imported("digest", account, digests)

    def imported_content(self, account: str, contents: list[str]) -> dict[str, set[str]]:
        """The same by content: also mail another program wrote differently."""
        return self._imported("content", account, contents)

    def _imported(self, column: str, account: str, keys: list[str]) -> dict[str, set[str]]:
        found: dict[str, set[str]] = {}
        for i in range(0, len(keys), 500):
            rows = self.query(
                f"SELECT {column} AS key, folder FROM imported_messages "  # noqa: S608 (constants)
                f"WHERE account = ? AND {column} IN (SELECT value FROM json_each(?))",
                (account, json.dumps(keys[i : i + 500])),
            )
            for r in rows:
                found.setdefault(r["key"], set()).add(r["folder"])
        return found

    def imported_folders(self, account: str) -> set[str]:
        """The names of all source folders that mail was imported from."""
        rows = self.query(
            "SELECT DISTINCT folder FROM imported_messages WHERE account = ?", (account,)
        )
        return {r["folder"] for r in rows}

    def imported_as(self, account: str, contents: list[str]) -> dict[str, list[tuple[str, str]]]:
        """The digests and source folders that mail with these contents has."""
        found: dict[str, list[tuple[str, str]]] = {}
        for i in range(0, len(contents), 500):
            rows = self.query(
                "SELECT content, digest, folder FROM imported_messages "
                "WHERE account = ? AND content IN (SELECT value FROM json_each(?))",
                (account, json.dumps(contents[i : i + 500])),
            )
            for r in rows:
                found.setdefault(r["content"], []).append((r["digest"], r["folder"]))
        return found

    def mark_imported(
        self, account: str, digest: str, folder: str, content: str, upload: dict[str, Any] | None
    ) -> None:
        """Remember an imported message; with ``upload``, queue it as well, both
        or neither."""
        now = time.time()
        with self.transaction() as conn:
            if upload is not None:
                conn.execute(
                    "INSERT INTO pending_ops (account, op, payload, created) VALUES (?, ?, ?, ?)",
                    (account, "import", json.dumps(upload), now),
                )
            conn.execute(
                "INSERT OR IGNORE INTO imported_messages "
                "(account, digest, folder, content, created) VALUES (?, ?, ?, ?, ?)",
                (account, digest, folder, content, now),
            )

    def forget_imported(self, account: str, digest: str, folder: str) -> None:
        """Forget one imported message: the next import tries it again."""
        self.execute(
            "DELETE FROM imported_messages WHERE account = ? AND digest = ? AND folder = ?",
            (account, digest, folder),
        )

    def forget_imports(self, account: str, uploaded: bool = False) -> None:
        """Forget all of them, or only those ``uploaded``, not still waiting."""
        waiting = (
            " AND (digest, folder) NOT IN (SELECT json_extract(payload, '$.imported[0]'), "
            "json_extract(payload, '$.imported[1]') FROM pending_ops "
            "WHERE account = ? AND (op = 'import') = 1 "
            "AND json_type(payload, '$.imported') = 'array')"
        )
        self.execute(
            "DELETE FROM imported_messages WHERE account = ?"  # noqa: S608 (constants)
            + (waiting if uploaded else ""),
            (account, account) if uploaded else (account,),
        )
