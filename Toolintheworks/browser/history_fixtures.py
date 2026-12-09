"""WIP needs to be improved

Inserts visit records directly into Chromium's History SQLite database
while the browser is closed. The records represent a configurable
timeline of hypothetical page interactions. When the browser reopens,
the history appears natively in the History page and the address bar.

Requires the browser to be closed during modification.
"""

import sqlite3
import time
from pathlib import Path

# Chromium epoch offset: microseconds from 1601-01-01 to Unix epoch 1970-01-01
_CHROMIUM_EPOCH_DELTA_US = 11644473600 * 1_000_000


def _chromium_time(unix_seconds: float) -> int:
    """Convert Unix seconds to Chromium's microseconds-since-1601 format."""
    return int((unix_seconds + 11644473600) * 1_000_000)


def insert_history(profile_dir: str, visits: list) -> int:
    """Insert visit records into Chromium's History database.

    ``profile_dir`` is the profile directory (containing ``Default/History``).
    ``visits`` is a list of ``{"url": str, "title": str, "days_ago": N}``
    dicts. Records are inserted with visit times relative to now.

    Returns the number of URLs inserted. The browser must be closed.
    """
    history_path = Path(profile_dir) / "Default" / "History"
    if not history_path.exists():
        raise FileNotFoundError(f"History database not found: {history_path}")
    conn = sqlite3.connect(str(history_path))
    try:
        now = time.time()
        count = 0
        for visit in visits:
            url = visit["url"]
            title = visit.get("title", url)
            days_ago = visit.get("days_ago", 0)
            visit_time = _chromium_time(now - days_ago * 86400)
            cursor = conn.execute(
                "INSERT INTO urls (url, title, visit_count, typed_count, "
                "last_visit_time, hidden) VALUES (?, ?, ?, ?, ?, 0)",
                (url, title, 1, 0, visit_time))
            url_id = cursor.lastrowid
            conn.execute(
                "INSERT INTO visits (url, visit_time, from_visit, transition, "
                "segment_id, visit_duration) VALUES (?, ?, 0, ?, 0, 0)",
                (url_id, visit_time, 805306368))  # 805306368 = TYPED | CHAIN_START | CHAIN_END
            count += 1
        conn.commit()
        return count
    finally:
        conn.close()


def read_history(profile_dir: str, limit: int = 50) -> list:
    """Read the most recent history records from a profile (for verification)."""
    history_path = Path(profile_dir) / "Default" / "History"
    if not history_path.exists():
        return []
    conn = sqlite3.connect(str(history_path))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT u.url, u.title, u.visit_count, u.last_visit_time "
            "FROM urls u WHERE u.hidden = 0 "
            "ORDER BY u.last_visit_time DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()
