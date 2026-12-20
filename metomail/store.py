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
    last_error TEXT
);
CREATE INDEX IF NOT EXISTS pending_ops_account ON pending_ops (account, id);
-- Messages imported into an account (metomail.importer), by a digest of their
-- bytes, so importing the same export or backup again adds nothing, and mail
-- deleted after an import does not come back with the next one.
CREATE TABLE IF NOT EXISTS imported (
    account TEXT NOT NULL,
    digest  TEXT NOT NULL,
    created REAL NOT NULL,
    PRIMARY KEY (account, digest)
);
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

    def pending_ops(self, account: str, limit: int = 500, after: int = 0) -> list[dict[str, Any]]:
        rows = self.query(
            "SELECT id, op, payload, attempts FROM pending_ops "
            "WHERE account = ? AND id > ? ORDER BY id LIMIT ?",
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

    def count_pending_ops(self, account: str) -> int:
        rows = self.query("SELECT COUNT(*) AS n FROM pending_ops WHERE account = ?", (account,))
        return int(rows[0]["n"])

    def finish_op(self, op_id: int) -> None:
        self.execute("DELETE FROM pending_ops WHERE id = ?", (op_id,))

    def fail_op(self, op_id: int, error: str) -> None:
        self.execute(
            "UPDATE pending_ops SET attempts = attempts + 1, last_error = ? WHERE id = ?",
            (error[:500], op_id),
        )

    # --- imported messages ----------------------------------------------------

    def imported(self, account: str, digests: list[str]) -> set[str]:
        """Which of ``digests`` were imported into ``account`` before."""
        found: set[str] = set()
        for i in range(0, len(digests), 500):
            chunk = digests[i : i + 500]
            rows = self.query(
                "SELECT digest FROM imported WHERE account = ? "
                "AND digest IN (SELECT value FROM json_each(?))",
                (account, json.dumps(chunk)),
            )
            found.update(r["digest"] for r in rows)
        return found

    def mark_imported(self, account: str, digests: list[str]) -> None:
        now = time.time()
        with self.transaction() as conn:
            conn.executemany(
                "INSERT OR IGNORE INTO imported (account, digest, created) VALUES (?, ?, ?)",
                [(account, d, now) for d in digests],
            )

    def forget_imported(self, account: str, digest: str | None = None) -> None:
        """Forget one imported message, or every one of an account."""
        if digest is None:
            self.execute("DELETE FROM imported WHERE account = ?", (account,))
        else:
            self.execute("DELETE FROM imported WHERE account = ? AND digest = ?", (account, digest))
