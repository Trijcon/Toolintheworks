"""SQLite database for durable application state.

Owns the accounts, registrations, and settings tables. Redis never stores
this data - it coordinates jobs only.
"""

import sqlite3
import threading
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT UNIQUE NOT NULL,
    password TEXT NOT NULL,
    email TEXT NOT NULL DEFAULT '',
    email_password TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'created',
    created_at REAL NOT NULL,
    verified_at REAL
);

CREATE TABLE IF NOT EXISTS registrations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL,
    password TEXT NOT NULL DEFAULT '',
    email TEXT NOT NULL DEFAULT '',
    email_password TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'created',
    history TEXT NOT NULL DEFAULT '[]',
    error TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def connect(db_path: str = "app.db") -> sqlite3.Connection:
    """Open the app database (creates schema); thread-safe for our use."""
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    # migrate pre-password databases
    cols = {r[1] for r in conn.execute("PRAGMA table_info(registrations)")}
    if "password" not in cols:
        conn.execute("ALTER TABLE registrations ADD COLUMN password TEXT NOT NULL DEFAULT ''")
    conn.commit()
    return conn
