"""SQLite store for workflow runs.

Implements the minimal protocol the WorkflowEngine needs
(create_run / get_run / set_step / set_steps / set_status / list_runs)
over the app database. Runs live in the same SQLite file as accounts and
registrations - durable, queryable, and resumable after restarts.
"""

import json
import sqlite3
import threading
import time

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
    updated_at REAL NOT NULL
);
"""


class WorkflowRunStore:
    """Persistence for workflow runs (protocol: engine-facing)."""

    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn
        self._lock = threading.Lock()
        cols = {r[1] for r in conn.execute("PRAGMA table_info(workflow_runs)")}
        if not cols:
            conn.executescript(SCHEMA)
            conn.commit()

    async def create_run(self, name: str, ref_id: int | None = None) -> int:
        ts = time.time()
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO workflow_runs (name, ref_id, status, steps, created_at, updated_at) "
                "VALUES (?, ?, 'running', '{}', ?, ?)",
                (name, ref_id, ts, ts),
            )
            self._conn.commit()
            return cur.lastrowid

    async def get_run(self, run_id: int) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM workflow_runs WHERE id = ?", (run_id,)
        ).fetchone()
        if row is None:
            return None
        record = dict(row)
        record["steps"] = json.loads(record["steps"])
        return record

    async def set_steps(self, run_id: int, steps: dict) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE workflow_runs SET steps = ?, updated_at = ? WHERE id = ?",
                (json.dumps(steps), time.time(), run_id),
            )
            self._conn.commit()

    async def set_step(self, run_id: int, name: str, status: str,
                       attempts: int, error: str = "") -> None:
        with self._lock:
            row = self._conn.execute(
                "SELECT steps FROM workflow_runs WHERE id = ?", (run_id,)
            ).fetchone()
            steps = json.loads(row["steps"]) if row else {}
            steps[name] = {
                "status": status, "attempts": attempts, "error": error,
                "at": time.time(),
            }
            self._conn.execute(
                "UPDATE workflow_runs SET steps = ?, current_step = ?, updated_at = ? "
                "WHERE id = ?",
                (json.dumps(steps), name, time.time(), run_id),
            )
            self._conn.commit()

    async def set_status(self, run_id: int, status: str, current_step: str = "",
                         blocked_reason: str = "") -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE workflow_runs SET status = ?, current_step = ?, "
                "blocked_reason = ?, updated_at = ? WHERE id = ?",
                (status, current_step, blocked_reason, time.time(), run_id),
            )
            self._conn.commit()

    async def list_runs(self, status: str | None = None) -> list[dict]:
        if status:
            rows = self._conn.execute(
                "SELECT * FROM workflow_runs WHERE status = ? ORDER BY created_at DESC",
                (status,),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM workflow_runs ORDER BY created_at DESC"
            ).fetchall()
        out = []
        for r in rows:
            record = dict(r)
            record["steps"] = json.loads(record["steps"])
            out.append(record)
        return out
