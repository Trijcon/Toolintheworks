"""SQLite-backed job ledger.

One store tracks every job's full lifecycle. Claiming is atomic via
``UPDATE ... RETURNING`` (SQLite >= 3.35, bundled with Python 3.11+), so
multiple workers can safely pull from the same table without taking each
other's jobs. All access happens on the event loop's thread - statements
are short and the connection is opened in WAL mode, so no locking machinery
is needed for the single-process fleet; the Redis backend (later phase)
replaces this file for multi-process/multi-machine deployments.
"""

import json
import sqlite3

from .exceptions import StoreError
from .jobs import (
    STATUS_DONE,
    STATUS_EXHAUSTED,
    STATUS_FAILED,
    STATUS_QUEUED,
    STATUS_RUNNING,
    TERMINAL_STATUSES,
    Job,
    JobSpec,
    now,
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    timeout_s REAL NOT NULL DEFAULT 60.0,
    next_attempt_at REAL,
    last_error TEXT,
    result TEXT,
    created_at REAL NOT NULL,
    started_at REAL,
    finished_at REAL
);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs (status);
"""


class JobStore:
    """SQLite ledger for the fleet's jobs."""

    def __init__(self, path: str = "fleet.db"):
        try:
            self._conn = sqlite3.connect(path)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(_SCHEMA)
            self._conn.commit()
        except sqlite3.Error as exc:
            raise StoreError(f"Could not open job store at {path!r}: {exc}") from exc
        self.path = path

    def close(self) -> None:
        self._conn.close()

    # -- writing ---------------------------------------------------------

    def enqueue(self, spec: JobSpec) -> int:
        """Insert a queued job; return its id."""
        cur = self._conn.execute(
            "INSERT INTO jobs (kind, payload, max_attempts, timeout_s, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (spec.kind, json.dumps(spec.payload), spec.max_attempts, spec.timeout_s, now()),
        )
        self._conn.commit()
        return cur.lastrowid

    def claim_next(self) -> Job | None:
        """Atomically claim the oldest runnable queued job, or return None."""
        ts = now()
        cur = self._conn.execute(
            "UPDATE jobs SET status = ?, attempts = attempts + 1, started_at = ? "
            "WHERE id = ("
            "  SELECT id FROM jobs"
            "  WHERE status = ? AND (next_attempt_at IS NULL OR next_attempt_at <= ?)"
            "  ORDER BY id LIMIT 1"
            ") "
            "RETURNING id, kind, payload, attempts, max_attempts, timeout_s",
            (STATUS_RUNNING, ts, STATUS_QUEUED, ts),
        )
        row = cur.fetchone()
        self._conn.commit()
        if row is None:
            return None
        return Job(
            id=row["id"],
            kind=row["kind"],
            payload=json.loads(row["payload"]),
            status=STATUS_RUNNING,
            attempts=row["attempts"],
            max_attempts=row["max_attempts"],
            timeout_s=row["timeout_s"],
        )

    def mark_done(self, job_id: int, result) -> None:
        self._conn.execute(
            "UPDATE jobs SET status = ?, result = ?, finished_at = ? WHERE id = ?",
            (STATUS_DONE, json.dumps(result), now(), job_id),
        )
        self._conn.commit()

    def mark_retry(self, job_id: int, error: str, delay_s: float) -> None:
        """Return a failed attempt to the queue after ``delay_s`` seconds."""
        next_at = now() + max(delay_s, 0.0)
        self._conn.execute(
            "UPDATE jobs SET status = ?, last_error = ?, next_attempt_at = ?, started_at = NULL "
            "WHERE id = ?",
            (STATUS_QUEUED, error, next_at, job_id),
        )
        self._conn.commit()

    def mark_exhausted(self, job_id: int, error: str) -> None:
        self._conn.execute(
            "UPDATE jobs SET status = ?, last_error = ?, finished_at = ? WHERE id = ?",
            (STATUS_EXHAUSTED, error, now(), job_id),
        )
        self._conn.commit()

    def mark_failed(self, job_id: int, error: str) -> None:
        """Permanent failure (unknown kind, unusable payload): no retries."""
        self._conn.execute(
            "UPDATE jobs SET status = ?, last_error = ?, finished_at = ? WHERE id = ?",
            (STATUS_FAILED, error, now(), job_id),
        )
        self._conn.commit()

    def requeue_running(self) -> int:
        """Put every running job back in the queue (used on graceful stop)."""
        cur = self._conn.execute(
            "UPDATE jobs SET status = ?, started_at = NULL WHERE status = ?",
            (STATUS_QUEUED, STATUS_RUNNING),
        )
        self._conn.commit()
        return cur.rowcount

    # -- reading ---------------------------------------------------------

    def get_job(self, job_id: int) -> dict | None:
        row = self._conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return dict(row) if row else None

    def counts(self) -> dict[str, int]:
        rows = self._conn.execute(
            "SELECT status, COUNT(*) AS n FROM jobs GROUP BY status"
        ).fetchall()
        tally = {row["status"]: row["n"] for row in rows}
        return {status: tally.get(status, 0) for status in
                (STATUS_QUEUED, STATUS_RUNNING, STATUS_DONE, STATUS_EXHAUSTED, STATUS_FAILED)}

    def unfinished_count(self) -> int:
        cur = self._conn.execute(
            "SELECT COUNT(*) AS n FROM jobs WHERE status IN (?, ?)",
            (STATUS_QUEUED, STATUS_RUNNING),
        )
        return cur.fetchone()["n"]
