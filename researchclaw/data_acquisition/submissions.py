"""Crash-safe deduplication of chargeable remote work across projects.

A lost response is not proof of rejection. Only a confirmed rejection may
release a reservation. The collector still has to verify every received file.
"""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import sqlite3
import time
import uuid


def request_key(service, parameters):
    data = json.dumps([service, parameters], sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


class Submissions:
    def __init__(self, folder: Path):
        folder.mkdir(exist_ok=True, parents=True)
        self.database = folder / "requests.sqlite3"
        if self.database.is_symlink() or folder.resolve() != folder.absolute():
            raise ValueError("提交记录目录无效")
        with self._connection() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS submitted (request TEXT PRIMARY KEY, "
                "attempt TEXT, state TEXT, updated REAL)"
            )

    @contextmanager
    def _connection(self):
        db = sqlite3.connect(self.database, timeout=30)
        try:
            db.execute("PRAGMA synchronous=FULL")
            with db:
                yield db
        finally:
            db.close()

    def existing(self, keys):
        with self._connection() as db:
            return {
                key
                for key in keys
                if db.execute(
                    "SELECT 1 FROM submitted WHERE request=? AND state != 'rejected'", (key,)
                ).fetchone()
            }

    def reserve(self, keys):
        """Persist the whole batch before leaving the host. Cooperating workers cannot double-submit."""
        attempt = uuid.uuid4().hex
        fresh = set()
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            for key in keys:
                changed = db.execute(
                    "INSERT INTO submitted VALUES (?,?,'pending',?) "
                    "ON CONFLICT(request) DO UPDATE SET attempt=excluded.attempt,state='pending',"
                    "updated=excluded.updated WHERE submitted.state='rejected'",
                    (key, attempt, time.time()),
                )
                if changed.rowcount:
                    fresh.add(key)
        return attempt, fresh

    def finish(self, attempt, *, accepted):
        state = "accepted" if accepted else "rejected"
        with self._connection() as db:
            db.execute(
                "UPDATE submitted SET state=?,updated=? WHERE attempt=? AND state='pending'",
                (state, time.time(), attempt),
            )

    def observed(self, keys):
        """Reconcile remote listings and durable receipts, including pre-journal runs."""
        with self._connection() as db:
            db.executemany(
                "INSERT INTO submitted VALUES (?,NULL,'accepted',?) "
                "ON CONFLICT(request) DO UPDATE SET state='accepted',updated=excluded.updated "
                "WHERE submitted.state!='accepted'",
                ((key, time.time()) for key in keys),
            )
