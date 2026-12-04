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
import threading
import uuid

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
    finished_at REAL,
    lease_expires_at REAL,
    worker_id TEXT,
    runs_on TEXT,
    fence TEXT
);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs (status);
"""



def _locked(fn):
    """Serialize store access across threads (check_same_thread=False)."""
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return fn(self, *args, **kwargs)
    return wrapper


class JobStore:
    """SQLite ledger for the fleet's jobs."""

    def __init__(self, path: str = "fleet.db"):
        try:
            # store calls may run on to_thread workers; serialize with a lock
            self._lock = threading.Lock()
            self._conn = sqlite3.connect(path, check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(_SCHEMA)
            # migrate pre-lease databases
            columns = {row[1] for row in self._conn.execute("PRAGMA table_info(jobs)")}
            for col, decl in (
                ("lease_expires_at", "REAL"),
                ("worker_id", "TEXT"),
                ("runs_on", "TEXT"),
                ("fence", "TEXT"),
            ):
                if col not in columns:
                    self._conn.execute(f"ALTER TABLE jobs ADD COLUMN {col} {decl}")
            self._conn.commit()
        except sqlite3.Error as exc:
            raise StoreError(f"Could not open job store at {path!r}: {exc}") from exc
        self.path = path

    def close(self) -> None:
        self._conn.close()

    # -- writing ---------------------------------------------------------

    @_locked
    def enqueue(self, spec: JobSpec) -> int:
        """Insert a queued job; return its id."""
        cur = self._conn.execute(
            "INSERT INTO jobs (kind, payload, max_attempts, timeout_s, runs_on, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (spec.kind, json.dumps(spec.payload), spec.max_attempts, spec.timeout_s,
             spec.runs_on, now()),
        )
        self._conn.commit()
        return cur.lastrowid

    @_locked
    def claim_next(
        self, worker_id: str | None = None, lease_s: float = 60.0, env: str = ""
    ) -> Job | None:
        """Atomically claim the oldest runnable job this environment may run.

        A job matches when its runs_on tag is empty (any environment) or
        equals ``env``. The claim records a lease (owner + expiry) so a
        reaper can detect and requeue jobs abandoned by dead workers.
        """
        ts = now()
        fence = uuid.uuid4().hex[:16]
        cur = self._conn.execute(
            "UPDATE jobs SET status = ?, attempts = attempts + 1, started_at = ?, "
            "worker_id = ?, lease_expires_at = ?, fence = ? "
            "WHERE id = ("
            "  SELECT id FROM jobs"
            "  WHERE status = ? AND (next_attempt_at IS NULL OR next_attempt_at <= ?)"
            "    AND (runs_on IS NULL OR runs_on = '' OR runs_on = ?)"
            "  ORDER BY id LIMIT 1"
            ") "
            "RETURNING id, kind, payload, attempts, max_attempts, timeout_s",
            (STATUS_RUNNING, ts, worker_id, ts + lease_s, fence, STATUS_QUEUED, ts, env),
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
            fence=fence,
        )

    @_locked
    def renew_lease(self, job_id: int, fence: str, lease_s: float) -> bool:
        """Extend the lease on a running job; False when lost or fenced out."""
        cur = self._conn.execute(
            "UPDATE jobs SET lease_expires_at = ? "
            "WHERE id = ? AND fence = ? AND status = ?",
            (now() + lease_s, job_id, fence, STATUS_RUNNING),
        )
        self._conn.commit()
        return cur.rowcount > 0

    @_locked
    def reap_expired(self) -> int:
        """Requeue running jobs whose lease expired (dead workers)."""
        cur = self._conn.execute(
            "UPDATE jobs SET status = ?, lease_expires_at = NULL, worker_id = NULL, started_at = NULL "
            "WHERE status = ? AND lease_expires_at IS NOT NULL AND lease_expires_at < ?",
            (STATUS_QUEUED, STATUS_RUNNING, now()),
        )
        self._conn.commit()
        return cur.rowcount

    @_locked
    def mark_done(self, job_id: int, result, worker_id: str | None = None, fence: str | None = None) -> bool:
        """Mark done. When ``fence`` is given, it is the sole ownership
        credential (a new claim generates a new fence, so stale attempts
        are refused)."""
        if fence:
            cur = self._conn.execute(
                "UPDATE jobs SET status = ?, result = ?, finished_at = ? "
                "WHERE id = ? AND fence = ? AND status = ?",
                (STATUS_DONE, json.dumps(result), now(), job_id, fence, STATUS_RUNNING),
            )
        elif worker_id:
            cur = self._conn.execute(
                "UPDATE jobs SET status = ?, result = ?, finished_at = ? "
                "WHERE id = ? AND worker_id = ? AND status = ?",
                (STATUS_DONE, json.dumps(result), now(), job_id, worker_id, STATUS_RUNNING),
            )
        else:
            cur = self._conn.execute(
                "UPDATE jobs SET status = ?, result = ?, finished_at = ? WHERE id = ?",
                (STATUS_DONE, json.dumps(result), now(), job_id),
            )
        self._conn.commit()
        return cur.rowcount > 0

    @_locked
    def mark_retry(self, job_id: int, error: str, delay_s: float, worker_id: str | None = None, fence: str | None = None) -> bool:
        """Return a failed attempt to the queue after ``delay_s`` seconds.
        When ``worker_id`` is given, only applies if that worker still owns
        the running job (lease fencing) - a stale worker cannot requeue a
        job another worker has reclaimed."""
        next_at = now() + max(delay_s, 0.0)
        if fence:
            cur = self._conn.execute(
                "UPDATE jobs SET status = ?, last_error = ?, next_attempt_at = ?, started_at = NULL "
                "WHERE id = ? AND fence = ? AND status = ?",
                (STATUS_QUEUED, error, next_at, job_id, fence, STATUS_RUNNING),
            )
        elif worker_id:
            cur = self._conn.execute(
                "UPDATE jobs SET status = ?, last_error = ?, next_attempt_at = ?, started_at = NULL "
                "WHERE id = ? AND worker_id = ? AND status = ?",
                (STATUS_QUEUED, error, next_at, job_id, worker_id, STATUS_RUNNING),
            )
        else:
            cur = self._conn.execute(
                "UPDATE jobs SET status = ?, last_error = ?, next_attempt_at = ?, started_at = NULL "
                "WHERE id = ? AND (fence IS NULL OR fence = '')",
                (STATUS_QUEUED, error, next_at, job_id),
            )
        self._conn.commit()
        return cur.rowcount > 0

    @_locked
    def mark_exhausted(self, job_id: int, error: str, worker_id: str | None = None, fence: str | None = None) -> bool:
        if fence:
            cur = self._conn.execute(
                "UPDATE jobs SET status = ?, last_error = ?, finished_at = ? "
                "WHERE id = ? AND fence = ? AND status = ?",
                (STATUS_EXHAUSTED, error, now(), job_id, fence, STATUS_RUNNING),
            )
        elif worker_id:
            cur = self._conn.execute(
                "UPDATE jobs SET status = ?, last_error = ?, finished_at = ? "
                "WHERE id = ? AND worker_id = ? AND status = ?",
                (STATUS_EXHAUSTED, error, now(), job_id, worker_id, STATUS_RUNNING),
            )
        else:
            cur = self._conn.execute(
                "UPDATE jobs SET status = ?, last_error = ?, finished_at = ? "
                "WHERE id = ? AND (fence IS NULL OR fence = '')",
                (STATUS_EXHAUSTED, error, now(), job_id),
            )
        self._conn.commit()
        return cur.rowcount > 0

    @_locked
    def mark_failed(self, job_id: int, error: str, worker_id: str | None = None, fence: str | None = None) -> bool:
        """Permanent failure (unknown kind, unusable payload): no retries."""
        if fence:
            cur = self._conn.execute(
                "UPDATE jobs SET status = ?, last_error = ?, finished_at = ? "
                "WHERE id = ? AND fence = ? AND status = ?",
                (STATUS_FAILED, error, now(), job_id, fence, STATUS_RUNNING),
            )
        elif worker_id:
            cur = self._conn.execute(
                "UPDATE jobs SET status = ?, last_error = ?, finished_at = ? "
                "WHERE id = ? AND worker_id = ? AND status = ?",
                (STATUS_FAILED, error, now(), job_id, worker_id, STATUS_RUNNING),
            )
        else:
            cur = self._conn.execute(
                "UPDATE jobs SET status = ?, last_error = ?, finished_at = ? "
                "WHERE id = ? AND (fence IS NULL OR fence = '')",
                (STATUS_FAILED, error, now(), job_id),
            )
        self._conn.commit()
        return cur.rowcount > 0

    @_locked
    def requeue_running(self) -> int:
        """Put every running job back in the queue (used on graceful stop)."""
        cur = self._conn.execute(
            "UPDATE jobs SET status = ?, started_at = NULL WHERE status = ?",
            (STATUS_QUEUED, STATUS_RUNNING),
        )
        self._conn.commit()
        return cur.rowcount

    # -- reading ---------------------------------------------------------

    @_locked
    def get_job(self, job_id: int) -> dict | None:
        row = self._conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return dict(row) if row else None

    @_locked
    def counts(self) -> dict[str, int]:
        rows = self._conn.execute(
            "SELECT status, COUNT(*) AS n FROM jobs GROUP BY status"
        ).fetchall()
        tally = {row["status"]: row["n"] for row in rows}
        return {status: tally.get(status, 0) for status in
                (STATUS_QUEUED, STATUS_RUNNING, STATUS_DONE, STATUS_EXHAUSTED, STATUS_FAILED)}

    @_locked
    def unfinished_count(self) -> int:
        cur = self._conn.execute(
            "SELECT COUNT(*) AS n FROM jobs WHERE status IN (?, ?)",
            (STATUS_QUEUED, STATUS_RUNNING),
        )
        return cur.fetchone()["n"]
