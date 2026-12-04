"""Account records and registration state persistence.

AccountStore: user-owned account records (username/password/email/state)
plus CSV/JSON export. Passwords live only in the app database (gitignored)
and in exports the user explicitly writes - never in job payloads.
RegistrationStore: registration lifecycle with validated state transitions
and a full history for crash recovery and auditing.
"""

from __future__ import annotations

import csv
import json
import sqlite3
import threading
import time

from .database import connect
from .states import ALL_STATES, CREATED, StateChange, validate_transition

EXPORT_COLUMNS = (
    "id", "username", "password", "email", "email_password",
    "status", "created_at", "verified_at",
)


class AccountStore:
    """User-owned Roblox account records."""

    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn
        self._lock = threading.Lock()

    def create(self, username: str, password: str, email: str = "",
               email_password: str = "", status: str = "created") -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO accounts (username, password, email, email_password, "
                "status, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (username, password, email, email_password, status, time.time()),
            )
            self._conn.commit()
            return cur.lastrowid

    def get(self, username: str) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM accounts WHERE username = ?", (username,)
        ).fetchone()
        return dict(row) if row else None

    def list(self) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM accounts ORDER BY created_at DESC"
        ).fetchall()
        return [dict(r) for r in rows]

    def set_status(self, username: str, status: str, verified: bool = False) -> None:
        with self._lock:
            if verified:
                self._conn.execute(
                    "UPDATE accounts SET status = ?, verified_at = ? WHERE username = ?",
                    (status, time.time(), username),
                )
            else:
                self._conn.execute(
                    "UPDATE accounts SET status = ? WHERE username = ?",
                    (status, username),
                )
            self._conn.commit()

    def attach_email(self, username: str, email: str, email_password: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE accounts SET email = ?, email_password = ? WHERE username = ?",
                (email, email_password, username),
            )
            self._conn.commit()

    MASKED = "***"

    def _masked(self, accounts: list[dict], include_secrets: bool) -> list[dict]:
        if include_secrets:
            return accounts
        out = []
        for account in accounts:
            row = dict(account)
            row["password"] = self.MASKED
            row["email_password"] = self.MASKED
            out.append(row)
        return out

    def export_json(self, include_secrets: bool = False) -> str:
        return json.dumps(
            self._masked(self.list(), include_secrets), indent=2, default=str
        )

    def export_csv(self, include_secrets: bool = False) -> str:
        import io

        rows = self._masked(self.list(), include_secrets)
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=list(EXPORT_COLUMNS))
        writer.writeheader()
        for row in rows:
            writer.writerow({col: row.get(col, "") for col in EXPORT_COLUMNS})
        return buf.getvalue()


class RegistrationStore:
    """Registration lifecycle records with validated state transitions."""

    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn
        self._lock = threading.Lock()

    def create(self, username: str, email: str = "", email_password: str = "",
               password: str = "", state: str = "created") -> int:
        """Create a registration record. ``password`` and ``state`` support
        resume (a restarted registration reuses the same credentials)."""
        ts = time.time()
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO registrations (username, email, email_password, password, "
                "state, history, error, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, '', ?, ?)",
                (username, email, email_password, password, state,
                 json.dumps([{"state": state, "at": ts, "note": ""}]), ts, ts),
            )
            self._conn.commit()
            return cur.lastrowid

    def get(self, reg_id: int) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM registrations WHERE id = ?", (reg_id,)
        ).fetchone()
        if row is None:
            return None
        record = dict(row)
        record["history"] = json.loads(record["history"])
        return record

    def set_state(self, reg_id: int, new_state: str, note: str = "") -> bool:
        """Transition the registration state (validated) and append history."""
        with self._lock:
            row = self._conn.execute(
                "SELECT state FROM registrations WHERE id = ?", (reg_id,)
            ).fetchone()
            if row is None:
                return False
            current = row["state"]
            error = validate_transition(current, new_state)
            if error:
                raise ValueError(error)
            ts = time.time()
            history = json.loads(
                self._conn.execute(
                    "SELECT history FROM registrations WHERE id = ?", (reg_id,)
                ).fetchone()["history"]
            )
            history.append({"state": new_state, "at": ts, "note": note})
            self._conn.execute(
                "UPDATE registrations SET state = ?, history = ?, updated_at = ? "
                "WHERE id = ?",
                (new_state, json.dumps(history), ts, reg_id),
            )
            self._conn.commit()
            return True

    def set_error(self, reg_id: int, error: str) -> None:
        """Record a failure: state -> failed with the reason (unless already
        terminal)."""
        with self._lock:
            row = self._conn.execute(
                "SELECT state FROM registrations WHERE id = ?", (reg_id,)
            ).fetchone()
            if row is None:
                return
            self._conn.execute(
                "UPDATE registrations SET state = ?, error = ?, updated_at = ? "
                "WHERE id = ?",
                ("failed", error, time.time(), reg_id),
            )
            self._conn.commit()

    def list_active(self) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM registrations WHERE state NOT IN "
            "('completed', 'failed', 'email_verified') ORDER BY created_at DESC"
        ).fetchall()
        out = []
        for r in rows:
            record = dict(r)
            record["history"] = json.loads(record["history"])
            out.append(record)
        return out

    def store_password(self, reg_id: int, password: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE registrations SET password = ? WHERE id = ?",
                (password, reg_id),
            )
            self._conn.commit()

    def attach_email(self, reg_id: int, email: str, email_password: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE registrations SET email = ?, email_password = ? WHERE id = ?",
                (email, email_password, reg_id),
            )
            self._conn.commit()


class SettingsStore:
    """Persisted key/value settings (overrides environment defaults)."""

    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn
        self._lock = threading.Lock()

    def set(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
            self._conn.commit()

    def get(self, key: str, default: str = "") -> str:
        row = self._conn.execute(
            "SELECT value FROM settings WHERE key = ?", (key,)
        ).fetchone()
        return row["value"] if row else default

    def all(self) -> dict[str, str]:
        rows = self._conn.execute("SELECT key, value FROM settings").fetchall()
        return {r["key"]: r["value"] for r in rows}
