"""SQLite store for workflow runs.

Implements the protocol the WorkflowEngine and the RecoverySupervisor
need over the app database: the engine's (create_run / get_run /
set_step / set_steps / set_status / list_runs) and, for the supervisor,
the lease that keeps two executors off one run, the bookkeeping that
paces retries, a log of what happened to each run, and the schedules
that start runs. Runs live in the same SQLite file as accounts and
registrations - durable, queryable, and resumable after restarts.
"""

import json
import sqlite3
import threading
import time

RUNNING, QUEUED, COMPLETED, FAILED, BLOCKED = (
    "running", "queued", "completed", "failed", "blocked")
STATUSES = (QUEUED, RUNNING, COMPLETED, FAILED, BLOCKED)
# a run in one of these states can be taken up
OPEN_STATUSES = (QUEUED, RUNNING, FAILED, BLOCKED)

SCHEMA = """
CREATE TABLE IF NOT EXISTS workflow_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    ref_id INTEGER,
    status TEXT NOT NULL DEFAULT 'running',
    current_step TEXT NOT NULL DEFAULT '',
    blocked_reason TEXT NOT NULL DEFAULT '',
    steps TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    params TEXT NOT NULL DEFAULT '{}',
    owner TEXT NOT NULL DEFAULT '',
    lease_at REAL,
    resumes INTEGER NOT NULL DEFAULT 0,
    not_before REAL,
    finished_at REAL
);

CREATE TABLE IF NOT EXISTS run_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL,
    at REAL NOT NULL,
    kind TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS run_events_of_run ON run_events (run_id, id);

CREATE TABLE IF NOT EXISTS workflow_schedules (
    name TEXT PRIMARY KEY,
    workflow TEXT NOT NULL,
    every_s REAL NOT NULL,
    params TEXT NOT NULL DEFAULT '{}',
    next_due REAL NOT NULL,
    last_run_id INTEGER,
    enabled INTEGER NOT NULL DEFAULT 1
);
"""

# columns added after the first release, for databases made before them
ADDED_COLUMNS = {
    "params": "TEXT NOT NULL DEFAULT '{}'",
    "owner": "TEXT NOT NULL DEFAULT ''",
    "lease_at": "REAL",
    "resumes": "INTEGER NOT NULL DEFAULT 0",
    "not_before": "REAL",
    "finished_at": "REAL",
}


class WorkflowRunStore:
    """Persistence for workflow runs (protocol: engine and supervisor)."""

    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn
        self._lock = threading.Lock()
        cols = {r[1] for r in conn.execute("PRAGMA table_info(workflow_runs)")}
        if not cols:
            conn.executescript(SCHEMA)
        else:
            for name, decl in ADDED_COLUMNS.items():
                if name not in cols:
                    conn.execute(f"ALTER TABLE workflow_runs ADD COLUMN {name} {decl}")
            conn.executescript(SCHEMA)          # the tables that may be missing
        conn.commit()

    # --- the engine's protocol ------------------------------------------------

    async def create_run(self, name: str, ref_id: int | None = None, *,
                         params: dict | None = None, owner: str = "",
                         status: str = RUNNING) -> int:
        if status not in STATUSES:
            raise ValueError(f"unknown run status {status!r}")
        ts = time.time()
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO workflow_runs (name, ref_id, status, steps, created_at, updated_at, "
                "params, owner, lease_at, finished_at) VALUES (?, ?, ?, '{}', ?, ?, ?, ?, ?, ?)",
                (name, ref_id, status, ts, ts, json.dumps(params or {}), owner,
                 ts if owner else None, ts if status in (COMPLETED, FAILED) else None),
            )
            self._conn.commit()
            return cur.lastrowid

    async def get_run(self, run_id: int) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM workflow_runs WHERE id = ?", (run_id,)
        ).fetchone()
        return self._run(row) if row is not None else None

    async def set_steps(self, run_id: int, steps: dict) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE workflow_runs SET steps = ?, updated_at = ? WHERE id = ?",
                (json.dumps(steps), time.time(), run_id),
            )
            self._conn.commit()

    async def set_step(self, run_id: int, name: str, status: str,
                       attempts: int, error: str = "", kind: str = "") -> None:
        """Record one attempt's outcome. ``kind`` says why it ended the way
        it did (fleet.engine.KIND_*); an empty kind is a plain success."""
        with self._lock:
            row = self._conn.execute(
                "SELECT steps FROM workflow_runs WHERE id = ?", (run_id,)
            ).fetchone()
            steps = json.loads(row["steps"]) if row else {}
            steps[name] = {
                "status": status, "attempts": attempts, "error": error,
                "kind": kind, "at": time.time(),
            }
            self._conn.execute(
                "UPDATE workflow_runs SET steps = ?, current_step = ?, updated_at = ? "
                "WHERE id = ?",
                (json.dumps(steps), name, time.time(), run_id),
            )
            self._conn.commit()

    async def set_status(self, run_id: int, status: str, current_step: str = "",
                         blocked_reason: str = "") -> None:
        if status not in STATUSES:
            raise ValueError(f"unknown run status {status!r}")
        ts = time.time()
        done = ts if status in (COMPLETED, FAILED) else None
        with self._lock:
            self._conn.execute(
                "UPDATE workflow_runs SET status = ?, current_step = ?, "
                "blocked_reason = ?, finished_at = ?, updated_at = ? WHERE id = ?",
                (status, current_step, blocked_reason, done, ts, run_id),
            )
            self._conn.commit()

    async def list_runs(self, status: str | None = None) -> "list[dict]":
        """Newest first; with ``status``, only the runs in that state."""
        if status:
            rows = self._conn.execute(
                "SELECT * FROM workflow_runs WHERE status = ? ORDER BY id DESC", (status,),
            ).fetchall()
        else:
            rows = self._conn.execute("SELECT * FROM workflow_runs ORDER BY id DESC").fetchall()
        return [self._run(row) for row in rows]

    # --- the lease: one executor per run --------------------------------------

    async def claim_run(self, run_id: int, owner: str, *, stale_after_s: float,
                        now: float | None = None) -> bool:
        """Take a run for ``owner``; True if this caller is now the only
        executor allowed to touch it.

        The claim is one conditional UPDATE, so of two executors trying at
        the same moment - in one process or in two - exactly one succeeds.
        A claim left by an executor that is gone counts as free once it is
        ``stale_after_s`` old; an executor may re-take its own run.
        """
        now = time.time() if now is None else now
        with self._lock:
            cur = self._conn.execute(
                "UPDATE workflow_runs SET owner = ?, lease_at = ? WHERE id = ? "
                f"AND status IN ({','.join('?' * len(OPEN_STATUSES))}) "
                "AND (owner = '' OR owner = ? OR lease_at IS NULL OR lease_at < ?)",
                (owner, now, run_id, *OPEN_STATUSES, owner, now - stale_after_s),
            )
            self._conn.commit()
            return cur.rowcount == 1

    async def heartbeat(self, run_id: int, owner: str, *,
                        now: float | None = None) -> bool:
        """Say the executor is still there. False: the run is no longer
        its own (taken over, or finished) - it must stop at once."""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE workflow_runs SET lease_at = ? WHERE id = ? AND owner = ?",
                (time.time() if now is None else now, run_id, owner),
            )
            self._conn.commit()
            return cur.rowcount == 1

    async def release_run(self, run_id: int, owner: str) -> None:
        """Give the run up (its state stays whatever the engine left)."""
        with self._lock:
            self._conn.execute(
                "UPDATE workflow_runs SET owner = '', lease_at = NULL, updated_at = ? "
                "WHERE id = ? AND owner = ?",
                (time.time(), run_id, owner),
            )
            self._conn.commit()

    async def postpone(self, run_id: int, not_before: float) -> None:
        """No supervisor is to take the run before this moment."""
        with self._lock:
            self._conn.execute(
                "UPDATE workflow_runs SET not_before = ?, updated_at = ? WHERE id = ?",
                (not_before, time.time(), run_id),
            )
            self._conn.commit()

    async def count_resume(self, run_id: int) -> int:
        """Count one resume of the run; returns how many that makes."""
        with self._lock:
            self._conn.execute(
                "UPDATE workflow_runs SET resumes = resumes + 1, updated_at = ? WHERE id = ?",
                (time.time(), run_id),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT resumes FROM workflow_runs WHERE id = ?", (run_id,)).fetchone()
            return row["resumes"] if row else 0

    # --- what happened to a run -------------------------------------------------

    async def record_event(self, run_id: int, kind: str, detail: str = "") -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO run_events (run_id, at, kind, detail) VALUES (?, ?, ?, ?)",
                (run_id, time.time(), kind, detail),
            )
            self._conn.commit()

    def events(self, run_id: int | None = None) -> "list[dict]":
        """The log of one run, or of every run, oldest first."""
        if run_id is None:
            rows = self._conn.execute("SELECT * FROM run_events ORDER BY id").fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM run_events WHERE run_id = ? ORDER BY id", (run_id,)).fetchall()
        return [dict(row) for row in rows]

    async def has_event(self, run_id: int, kind: str) -> bool:
        """Whether the run's log already holds an event of this kind - the
        guard that keeps one-time decisions (parked, exhausted) said once."""
        row = self._conn.execute(
            "SELECT 1 FROM run_events WHERE run_id = ? AND kind = ? LIMIT 1",
            (run_id, kind),
        ).fetchone()
        return row is not None

    def event_counts(self) -> dict:
        rows = self._conn.execute(
            "SELECT kind, COUNT(*) AS n FROM run_events GROUP BY kind").fetchall()
        return {row["kind"]: row["n"] for row in rows}

    # --- schedules: what starts runs when no one is at the keyboard ------------

    async def ensure_schedules(self, schedules: "list[dict]") -> "list[str]":
        """Create or update the given schedules (``name``, ``workflow``,
        ``every_s``, ``params``, ``enabled``); returns their names in order.
        A schedule that already exists keeps when it is next due."""
        names = []
        with self._lock:
            for schedule in schedules:
                every = float(schedule["every_s"])
                if every <= 0:
                    raise ValueError(f"schedule {schedule['name']!r}: every_s must be above 0")
                known = self._conn.execute(
                    "SELECT name FROM workflow_schedules WHERE name = ?",
                    (schedule["name"],)).fetchone()
                if known is None:
                    self._conn.execute(
                        "INSERT INTO workflow_schedules (name, workflow, every_s, params, "
                        "next_due, enabled) VALUES (?, ?, ?, ?, ?, ?)",
                        (schedule["name"], schedule["workflow"], every,
                         json.dumps(schedule.get("params") or {}),
                         float(schedule.get("first_due", time.time())),
                         int(schedule.get("enabled", True))))
                else:
                    self._conn.execute(
                        "UPDATE workflow_schedules SET workflow = ?, every_s = ?, params = ?, "
                        "enabled = ? WHERE name = ?",
                        (schedule["workflow"], every, json.dumps(schedule.get("params") or {}),
                         int(schedule.get("enabled", True)), schedule["name"]))
                names.append(schedule["name"])
            self._conn.commit()
        return names

    async def due_schedules(self, now: float | None = None) -> "list[dict]":
        """Start a queued run for every schedule that is due, and move each
        one period on - so after a long pause one run starts, not one for
        every period missed. Returns ``[{schedule, run_id}]``."""
        now = time.time() if now is None else now
        started = []
        with self._lock:
            due = self._conn.execute(
                "SELECT * FROM workflow_schedules WHERE enabled = 1 AND next_due <= ? "
                "ORDER BY next_due", (now,)).fetchall()
            for row in due:
                schedule = dict(row)
                nxt = schedule["next_due"] + schedule["every_s"]
                if nxt <= now:                       # it kept coming due while nobody looked
                    nxt = now + schedule["every_s"]
                cur = self._conn.execute(
                    "INSERT INTO workflow_runs (name, ref_id, status, steps, created_at, "
                    "updated_at, params) VALUES (?, NULL, ?, '{}', ?, ?, ?)",
                    (schedule["workflow"], QUEUED, now, now, schedule["params"]))
                self._conn.execute(
                    "UPDATE workflow_schedules SET next_due = ?, last_run_id = ? WHERE name = ?",
                    (nxt, cur.lastrowid, schedule["name"]))
                self._conn.execute(
                    "INSERT INTO run_events (run_id, at, kind, detail) VALUES (?, ?, ?, ?)",
                    (cur.lastrowid, now, "scheduled", schedule["name"]))
                started.append({"schedule": schedule["name"], "run_id": cur.lastrowid})
            self._conn.commit()
        return started

    def schedules(self) -> "list[dict]":
        rows = self._conn.execute("SELECT * FROM workflow_schedules ORDER BY name").fetchall()
        out = []
        for row in rows:
            record = dict(row)
            record["params"] = json.loads(record["params"])
            record["enabled"] = bool(record["enabled"])
            out.append(record)
        return out

    # --- helpers ----------------------------------------------------------------

    @staticmethod
    def _run(row) -> dict:
        record = dict(row)
        record["steps"] = json.loads(record["steps"])
        record["params"] = json.loads(record["params"])
        return record
