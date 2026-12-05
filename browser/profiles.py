"""Persistent browser profiles: the session lifecycle.

A profile is a browser user-data directory plus a record. Every open
launches a browser on that directory, so cookies, local storage, cache
and history are exactly what earlier opens left there: the session
continues, and nothing is written between opens. The record lists every
open, which is the profile's whole history.

    store = ProfileStore("profiles")
    store.create("tester")
    async with open_profile(store, "tester", headless=True) as (profile, session):
        result = await visit(session, "http://127.0.0.1:8000/")

``snapshot`` exports a profile's cookies and local storage in Playwright's
storage-state format; ``restore`` empties a profile and loads such a file,
so a test can start from one known state as often as it needs to. Neither
requests anything from a site (see :func:`show_origins_offline`).

Two kinds of profile keep test work and live sessions apart. A ``live``
profile is what workflows run in; it never has a simulated clock. A
``test`` profile (``create --test``) is the only kind a :class:`PageClock`
may be installed on, and workflows refuse it.

While a profile is in use it is claimed (:func:`claim_profile`): one
process at a time, whether that is the command line, a workflow or the
session manager, and a claim does not survive the process that holds it.
"""

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote, urlsplit

from .clock import PageClock, format_duration
from .exceptions import (
    ClockNotAuthorizedError,
    ProfileInUseError,
    UnknownProfileError,
)
from .locks import FileLock
from .manager import BrowserManager
from .session import Session

logger = logging.getLogger(__name__)

#: Environment variable that moves the default profile directory.
ROOT_ENV = "TOOLINTHEWORKS_PROFILES"
DEFAULT_ROOT = "profiles"
#: A session older than this is reported due for renewal (0 = never).
DEFAULT_RENEW_AFTER_S = 7 * 86400.0
#: Key under which ``snapshot`` notes when and for which profile it was taken.
STATE_NOTE_KEY = "_toolintheworks"
STATE_DIGEST_KEY = "_digest"           # sha256 of the state, without the note
#: How long ``wipe`` waits for a directory Chromium has not released yet.
WIPE_ATTEMPTS = 50
WIPE_RETRY_S = 0.1
#: Every profile event is appended to this file in the root, one JSON object per line.
EVENT_LOG = "events.jsonl"

LIVE = "live"
TEST = "test"
ACTIVE = "active"
MAINTAINING = "maintaining"      # the session manager is working on it right now
RETIRED = "retired"

SCHEMA = """
CREATE TABLE IF NOT EXISTS profiles (
    name TEXT PRIMARY KEY,
    path TEXT NOT NULL,
    created_at REAL NOT NULL,
    last_opened_at REAL,
    opens INTEGER NOT NULL DEFAULT 0,
    visits INTEGER NOT NULL DEFAULT 0,
    renew_after_s REAL NOT NULL,
    launch_options TEXT NOT NULL DEFAULT '{}',
    origins TEXT NOT NULL DEFAULT '[]',
    kind TEXT NOT NULL DEFAULT 'live',
    status TEXT NOT NULL DEFAULT 'active',
    generation INTEGER NOT NULL DEFAULT 1,
    policy TEXT NOT NULL DEFAULT '{}',
    last_maintenance_at REAL,
    maintenances INTEGER NOT NULL DEFAULT 0,
    failures INTEGER NOT NULL DEFAULT 0,
    restores INTEGER NOT NULL DEFAULT 0,
    retired_at REAL
);
CREATE TABLE IF NOT EXISTS profile_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    profile TEXT NOT NULL,
    at REAL NOT NULL,
    kind TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS profile_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    profile TEXT NOT NULL,
    generation INTEGER NOT NULL DEFAULT 1,
    started_at REAL NOT NULL,
    duration_ms REAL NOT NULL,
    trigger TEXT NOT NULL DEFAULT '',
    health TEXT NOT NULL,
    action TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS profile_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    profile TEXT NOT NULL,
    generation INTEGER NOT NULL DEFAULT 1,
    path TEXT NOT NULL,
    captured_at REAL NOT NULL,
    cookies INTEGER NOT NULL,
    origins INTEGER NOT NULL,
    kind TEXT NOT NULL DEFAULT 'manual'
);
"""

# Columns added after the first release. A store written before them is
# brought up to date when it is opened, so nothing has to be migrated by hand.
_ADDED_COLUMNS = (
    ("kind", "TEXT NOT NULL DEFAULT 'live'"),
    ("status", "TEXT NOT NULL DEFAULT 'active'"),
    ("generation", "INTEGER NOT NULL DEFAULT 1"),
    ("policy", "TEXT NOT NULL DEFAULT '{}'"),
    ("last_maintenance_at", "REAL"),
    ("maintenances", "INTEGER NOT NULL DEFAULT 0"),
    ("failures", "INTEGER NOT NULL DEFAULT 0"),
    ("restores", "INTEGER NOT NULL DEFAULT 0"),
    ("retired_at", "REAL"),
)

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def default_root() -> Path:
    """Where profiles live unless a root is given: TOOLINTHEWORKS_PROFILES, else ``profiles/``."""
    return Path(os.environ.get(ROOT_ENV) or DEFAULT_ROOT).expanduser().resolve()


def valid_name(name: str) -> bool:
    """A profile name is also a directory name."""
    return bool(_NAME.match(name or "")) and name != "profiles.db"


def origin_of(url: str) -> str:
    """``https://example.com:8443/a/b?x=1`` -> ``https://example.com:8443``."""
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def proxy_option(url: str) -> dict:
    """Playwright's ``proxy`` option for ``scheme://user:pass@host:port``."""
    parsed = urlsplit(url.strip() if "://" in url else f"http://{url.strip()}")
    if not parsed.hostname or not parsed.port:
        raise ValueError(f"Cannot parse proxy {url!r}: it needs a host and a port.")
    option = {"server": f"{parsed.scheme}://{parsed.hostname}:{parsed.port}"}
    if parsed.username is not None:
        option["username"] = unquote(parsed.username)
    if parsed.password is not None:
        option["password"] = unquote(parsed.password)
    return option


@dataclass
class Profile:
    """One persistent session: its directory, when it began, and its options.

    ``launch_options`` are passed to ``launch_persistent_context`` every
    time (user agent, locale, time zone, viewport, proxy): Chromium does
    not keep those with the profile, so the tool does. ``origins`` are
    the sites the profile was opened on - the ones ``snapshot`` reads.
    ``policy`` holds the session manager's rules for it (maintain_every_s,
    expires_after_s, renew_after_s, snapshot_every, keep_snapshots,
    on_unhealthy, replace_on_retire); a profile made by hand has ``{}``.
    """

    name: str
    path: str
    created_at: float
    last_opened_at: float | None = None
    opens: int = 0
    visits: int = 0
    renew_after_s: float = DEFAULT_RENEW_AFTER_S
    launch_options: dict = field(default_factory=dict)
    origins: list = field(default_factory=list)
    kind: str = LIVE
    status: str = ACTIVE
    generation: int = 1
    policy: dict = field(default_factory=dict)
    last_maintenance_at: float | None = None
    maintenances: int = 0
    failures: int = 0
    restores: int = 0
    retired_at: float | None = None

    def age(self, now: float | None = None) -> timedelta:
        """How long ago the session began."""
        return timedelta(seconds=(time.time() if now is None else now) - self.created_at)

    def due_for_renewal(self, now: float | None = None) -> bool:
        """True once the session is older than ``renew_after_s`` (0 = never)."""
        return self.renew_after_s > 0 and self.age(now) >= timedelta(seconds=self.renew_after_s)


def format_policy(policy: dict) -> str:
    """A policy on one line: ``maintain every 6h, expires after 30d, ...``."""
    if not policy:
        return "not managed (no session manager policy)"
    never = lambda seconds: "never" if not seconds else format_duration(timedelta(seconds=seconds))
    return (f"maintain every {never(policy.get('maintain_every_s'))}, "
            f"expires after {never(policy.get('expires_after_s'))}, "
            f"renew after {never(policy.get('renew_after_s'))}, "
            f"snapshot every {policy.get('snapshot_every') or 'never'}, "
            f"keep {policy.get('keep_snapshots') or 'all'}, "
            f"on unhealthy: {policy.get('on_unhealthy', 'restore')}, "
            f"replace on retire: {'yes' if policy.get('replace_on_retire', True) else 'no'}, "
            f"open tries: {policy.get('open_attempts', 2)}")


class ProfileStore:
    """The profiles of one directory, recorded in ``<root>/profiles.db``.

    Next to the database the root holds the profile directories, the
    claim files (``<name>.lock``), automatic snapshots
    (``snapshots/<name>/``) and ``events.jsonl``, one line per profile
    event. A profile directory holds real sessions - cookies are
    credentials - so the root is private to its user and never committed
    (the default ``profiles/`` is gitignored).
    """

    def __init__(self, root: str | Path | None = None):
        self.root = Path(root).expanduser().resolve() if root is not None else default_root()
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "profiles.db"
        #: Where the record gets its time from; the session manager installs
        #: its own clock here, so the record and the schedule always agree.
        self.now = time.time
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA)
        columns = {row[1] for row in self._conn.execute("PRAGMA table_info(profiles)")}
        for name, declaration in _ADDED_COLUMNS:
            if name not in columns:
                self._conn.execute(f"ALTER TABLE profiles ADD COLUMN {name} {declaration}")
        self._conn.commit()

    def __enter__(self) -> "ProfileStore":
        return self

    def __exit__(self, *exc) -> bool:
        self.close()
        return False

    def close(self) -> None:
        self._conn.close()

    # --- the record ---

    def create(
        self,
        name: str,
        *,
        renew_after_s: float = DEFAULT_RENEW_AFTER_S,
        launch_options: dict | None = None,
        kind: str = LIVE,
        policy: dict | None = None,
        detail: str = "",
    ) -> Profile:
        """Add a profile: a record plus an empty directory under the root."""
        if not valid_name(name):
            raise ValueError(
                f"Profile name {name!r} is not usable as a directory name: use up to "
                "64 letters, digits, '.', '_' or '-', starting with a letter or digit."
            )
        if renew_after_s < 0:
            raise ValueError("renew_after_s must be 0 (never) or positive.")
        if kind not in (LIVE, TEST):
            raise ValueError(f"Profile kind must be '{LIVE}' or '{TEST}', got {kind!r}.")
        path = self.root / name
        with self._lock:
            if self._row(name) is not None:
                raise ValueError(f"Profile {name!r} already exists.")
            if path.exists() and not path.is_dir():
                raise ValueError(f"{path} exists and is not a directory.")
            path.mkdir(exist_ok=True)
            self._conn.execute(
                "INSERT INTO profiles (name, path, created_at, renew_after_s, launch_options, "
                "kind, policy) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (name, str(path), self.now(), float(renew_after_s),
                 json.dumps(dict(launch_options or {})), kind, json.dumps(dict(policy or {}))),
            )
            self._conn.commit()
            self._event(name, "create", detail)
        return self.get(name)

    def get(self, name: str) -> Profile:
        row = self._row(name)
        if row is None:
            raise UnknownProfileError(f"Unknown profile {name!r}.")
        return self._profile(row)

    def list(self) -> list[Profile]:
        rows = self._conn.execute("SELECT * FROM profiles ORDER BY created_at, name").fetchall()
        return [self._profile(row) for row in rows]

    def delete(self, name: str) -> Profile:
        """Remove a profile's record and everything its browser stored."""
        profile = self.get(name)
        if Path(profile.path).exists():
            try:
                shutil.rmtree(profile.path)
            except OSError as exc:
                raise ProfileInUseError(
                    f"Could not remove {profile.path}: {exc}. Close the browser "
                    "that has this profile open."
                ) from exc
        with self._lock:
            self._conn.execute("DELETE FROM profiles WHERE name = ?", (name,))
            self._conn.execute("DELETE FROM profile_events WHERE profile = ?", (name,))
            self._conn.execute("DELETE FROM profile_runs WHERE profile = ?", (name,))
            self._conn.execute("DELETE FROM profile_snapshots WHERE profile = ?", (name,))
            self._conn.commit()
        try:
            self.lock_path(name).unlink(missing_ok=True)
        except OSError:
            pass            # still claimed elsewhere: the file is harmless
        return profile

    def record_open(self, profile: Profile, *, reason: str = "visit") -> Profile:
        """Note that the profile's browser was launched, and why."""
        now = self.now()
        with self._lock:
            self._conn.execute(
                "UPDATE profiles SET opens = opens + 1, last_opened_at = ? WHERE name = ?",
                (now, profile.name),
            )
            self._conn.commit()
            self._event(profile.name, "open", reason)
        return self.get(profile.name)

    def record_visits(self, profile: Profile, count: int, origins=()) -> Profile:
        """Count visits and remember the origins they were made to."""
        known = list(profile.origins)
        for origin in origins:
            if origin and origin not in known:
                known.append(origin)
        with self._lock:
            self._conn.execute(
                "UPDATE profiles SET visits = visits + ?, origins = ? WHERE name = ?",
                (count, json.dumps(known), profile.name),
            )
            self._conn.commit()
        return self.get(profile.name)

    def set_created_at(self, name: str, created_at: float) -> Profile:
        """Move the moment the session began (``restore`` sets it to the
        captured session's start)."""
        with self._lock:
            self._conn.execute(
                "UPDATE profiles SET created_at = ? WHERE name = ?", (created_at, name)
            )
            self._conn.commit()
        return self.get(name)

    def set_origins(self, name: str, origins) -> Profile:
        with self._lock:
            self._conn.execute(
                "UPDATE profiles SET origins = ? WHERE name = ?", (json.dumps(list(origins)), name)
            )
            self._conn.commit()
        return self.get(name)

    def set_status(self, name: str, status: str) -> Profile:
        with self._lock:
            self._conn.execute("UPDATE profiles SET status = ? WHERE name = ?", (status, name))
            self._conn.commit()
        return self.get(name)

    def set_policy(
        self, name: str, policy: dict, *, launch_options: dict | None = None
    ) -> Profile:
        """Bring a profile's rules (and, if given, its launch options) in line
        with its configuration. The renewal age lives in its own column too."""
        with self._lock:
            self._conn.execute(
                "UPDATE profiles SET policy = ?, renew_after_s = ? WHERE name = ?",
                (json.dumps(dict(policy)), float(policy.get("renew_after_s", 0.0)), name),
            )
            if launch_options is not None:
                self._conn.execute(
                    "UPDATE profiles SET launch_options = ? WHERE name = ?",
                    (json.dumps(dict(launch_options)), name),
                )
            self._conn.commit()
        return self.get(name)

    def record_restore(self, name: str) -> Profile:
        with self._lock:
            self._conn.execute(
                "UPDATE profiles SET restores = restores + 1 WHERE name = ?", (name,)
            )
            self._conn.commit()
        return self.get(name)

    def record_maintenance(
        self,
        profile: Profile,
        *,
        duration_ms: float,
        trigger: str,
        health: str,
        action: str = "",
        error: str = "",
        count: bool = True,
    ) -> Profile:
        """Write one maintenance run into the ledger and bring the profile
        back from ``maintaining``. ``health`` is ok, unhealthy or skipped;
        a skipped run is logged but does not count as a maintenance."""
        now = self.now()
        with self._lock:
            self._conn.execute(
                "INSERT INTO profile_runs (profile, generation, started_at, duration_ms, "
                "trigger, health, action, error) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (profile.name, profile.generation, now - duration_ms / 1000, duration_ms,
                 trigger, health, action, error),
            )
            if health == "skipped" or not count:
                self._conn.execute("UPDATE profiles SET status = ? WHERE name = ?",
                                   (ACTIVE, profile.name))
            else:
                self._conn.execute(
                    "UPDATE profiles SET status = ?, last_maintenance_at = ?, "
                    "maintenances = maintenances + ?, failures = failures + ? WHERE name = ?",
                    (ACTIVE, now, 1 if health == "ok" else 0,
                     0 if health == "ok" else 1, profile.name),
                )
            self._conn.commit()
            self._event(profile.name, "maintain", _maintenance_detail(
                trigger, health, duration_ms, action, error))
        return self.get(profile.name)

    def retire(self, name: str, *, replace: bool) -> Profile:
        """End the profile's current generation. With ``replace`` the same
        name continues at once as a fresh session (generation + 1);
        without, the record stays as ``retired`` for the history."""
        now = self.now()
        with self._lock:
            profile = self.get(name)
            self._conn.execute(
                "UPDATE profiles SET status = ?, retired_at = ? WHERE name = ?",
                (RETIRED, now, name),
            )
            self._event(name, "retire", f"generation {profile.generation}")
            if replace:
                self._conn.execute(
                    "UPDATE profiles SET status = ?, created_at = ?, generation = generation + 1, "
                    "last_opened_at = NULL, last_maintenance_at = NULL, opens = 0, visits = 0, "
                    "maintenances = 0, failures = 0, restores = 0, retired_at = NULL, "
                    "origins = '[]' WHERE name = ?",
                    (ACTIVE, now, name),
                )
                self._event(name, "replace", f"generation {profile.generation + 1}")
            self._conn.commit()
        return self.get(name)

    def event(self, name: str, kind: str, detail: str = "") -> None:
        with self._lock:
            self._event(name, kind, detail)

    # quoted: inside this class body ``list`` is the method defined above
    def events(self, name: str) -> "list[dict]":
        rows = self._conn.execute(
            "SELECT at, kind, detail FROM profile_events WHERE profile = ? ORDER BY id",
            (name,),
        ).fetchall()
        return [{"at": row["at"], "kind": row["kind"], "detail": row["detail"]} for row in rows]

    # --- snapshots ---

    def record_snapshot(
        self, profile: Profile, path, *, captured_at: float, cookies: int, origins: int,
        kind: str = "manual",
    ) -> dict:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO profile_snapshots (profile, generation, path, captured_at, "
                "cookies, origins, kind) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (profile.name, profile.generation, str(path), captured_at, cookies, origins, kind),
            )
            self._conn.commit()
            self._event(profile.name, "snapshot", f"{kind} {path}")
            row = self._conn.execute(
                "SELECT * FROM profile_snapshots WHERE id = ?", (cur.lastrowid,)).fetchone()
        return self._snapshot(row)

    def snapshots(self, name: str) -> "list[dict]":
        rows = self._conn.execute(
            "SELECT * FROM profile_snapshots WHERE profile = ? ORDER BY id", (name,)
        ).fetchall()
        return [self._snapshot(row) for row in rows]

    def latest_snapshot(
        self, name: str, *, generation: int | None = None, kind: str | None = None
    ) -> dict | None:
        """The newest snapshot of a profile (optionally of one generation
        or kind), or ``None``."""
        found = [snap for snap in self.snapshots(name)
                 if (generation is None or snap["generation"] == generation)
                 and (kind is None or snap["kind"] == kind)]
        return found[-1] if found else None

    def prune_snapshots(self, name: str, *, keep: int, generation: int) -> "list[str]":
        """Delete the oldest automatic snapshots beyond ``keep`` - files
        and records. Snapshots taken by hand are never touched."""
        if keep < 1:
            return []
        automatic = [snap for snap in self.snapshots(name)
                     if snap["kind"] == "auto" and snap["generation"] == generation]
        removed = []
        for snap in automatic[:-keep]:
            Path(snap["path"]).unlink(missing_ok=True)
            with self._lock:
                self._conn.execute("DELETE FROM profile_snapshots WHERE id = ?", (snap["id"],))
                self._conn.commit()
            removed.append(snap["path"])
        return removed

    def snapshots_all(self) -> "list[dict]":
        rows = self._conn.execute("SELECT * FROM profile_snapshots ORDER BY id").fetchall()
        return [self._snapshot(row) for row in rows]

    @staticmethod
    def _snapshot(row) -> dict:
        return {"id": row["id"], "profile": row["profile"], "generation": row["generation"],
                "path": row["path"], "captured_at": row["captured_at"], "cookies": row["cookies"],
                "origins": row["origins"], "kind": row["kind"]}

    # --- runs and metrics ---

    def runs(self, name: str | None = None) -> "list[dict]":
        if name is None:
            rows = self._conn.execute("SELECT * FROM profile_runs ORDER BY id").fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM profile_runs WHERE profile = ? ORDER BY id", (name,)
            ).fetchall()
        return [dict(row) for row in rows]

    def metrics(self, now: float | None = None) -> dict:
        """What has happened to each profile, from the recorded runs, and
        the state of each session now.

        The counts come from the ledger, so they add up across
        generations; the state (status, generation, opens, visits) is
        that of the current generation.
        """
        now = self.now() if now is None else now
        counted: dict[str, dict] = {}

        def entry(name: str) -> dict:
            return counted.setdefault(name, {
                "runs": 0, "ok": 0, "unhealthy": 0, "errors": 0, "skipped": 0, "restored": 0,
                "rebuilt": 0, "retired": 0, "durations_ms": []})

        all_runs = self.runs()
        for run in all_runs:
            item = entry(run["profile"])
            item["runs"] += 1
            if run["health"] in ("ok", "unhealthy", "skipped"):
                item[run["health"]] += 1
            elif run["health"] == "error":
                item["errors"] += 1
            action = run["action"]
            item["restored"] += action.startswith("restored")
            item["rebuilt"] += action.startswith("rebuilt")
            # counted by the retirement itself, not again by the run that asked for it
            item["retired"] += run["health"] == "retired"
            item["durations_ms"].append(run["duration_ms"])

        snapshots: dict[str, int] = {}
        for snap in self.snapshots_all():
            snapshots[snap["profile"]] = snapshots.get(snap["profile"], 0) + 1

        profiles = {profile.name: profile for profile in self.list()}
        per_profile = {}
        for name in sorted(set(counted) | set(profiles)):
            item = entry(name)
            durations = item.pop("durations_ms")
            profile = profiles.get(name)
            per_profile[name] = {
                **item,
                "status": profile.status if profile else RETIRED,
                "kind": profile.kind if profile else LIVE,
                "generation": profile.generation if profile else 0,
                "age_s": round(now - profile.created_at, 3) if profile else None,
                "opens": profile.opens if profile else 0,
                "visits": profile.visits if profile else 0,
                "since_last_maintenance_s": (round(now - profile.last_maintenance_at, 3)
                                             if profile and profile.last_maintenance_at else None),
                "snapshots": snapshots.get(name, 0),
                "duration_ms": {
                    "mean": round(sum(durations) / len(durations), 1) if durations else None,
                    "max": round(max(durations), 1) if durations else None,
                },
            }
        every = list(per_profile.values())
        totals = {key: sum(item[key] for item in every) for key in (
            "runs", "ok", "unhealthy", "errors", "skipped", "restored", "rebuilt", "retired",
            "snapshots")}
        totals["profiles"] = len(profiles)
        durations = [run["duration_ms"] for run in all_runs if run["health"] != "retired"]
        totals["duration_ms"] = {
            "mean": round(sum(durations) / len(durations), 1) if durations else None,
            "max": round(max(durations), 1) if durations else None,
        }
        return {"profiles": per_profile, "totals": totals}

    # --- claims and internals ---

    def lock_path(self, name: str) -> Path:
        """The file whose lock is the claim on a profile."""
        return self.root / f"{name}.lock"

    @property
    def manager_lock_path(self) -> Path:
        """The claim of the one session manager allowed on this root."""
        return self.root / ".manager.lock"

    def _row(self, name: str):
        return self._conn.execute("SELECT * FROM profiles WHERE name = ?", (name,)).fetchone()

    def _event(self, name: str, kind: str, detail: str) -> None:
        at = self.now()
        self._conn.execute(
            "INSERT INTO profile_events (profile, at, kind, detail) VALUES (?, ?, ?, ?)",
            (name, at, kind, detail),
        )
        self._conn.commit()
        _log_event(self.root / EVENT_LOG, at, name, kind, detail)

    @staticmethod
    def _profile(row) -> Profile:
        return Profile(
            name=row["name"],
            path=row["path"],
            created_at=row["created_at"],
            last_opened_at=row["last_opened_at"],
            opens=row["opens"],
            visits=row["visits"],
            renew_after_s=row["renew_after_s"],
            launch_options=json.loads(row["launch_options"]),
            origins=json.loads(row["origins"]),
            kind=row["kind"],
            status=row["status"],
            generation=row["generation"],
            policy=json.loads(row["policy"]),
            last_maintenance_at=row["last_maintenance_at"],
            maintenances=row["maintenances"],
            failures=row["failures"],
            restores=row["restores"],
            retired_at=row["retired_at"],
        )


def _maintenance_detail(trigger: str, health: str, duration_ms: float, action: str,
                        error: str) -> str:
    detail = f"{trigger}: {health} in {duration_ms:.0f} ms"
    if action:
        detail += f", {action}"
    if error:
        detail += f" - {error}"
    return detail


def _log_event(path: Path, at: float, name: str, kind: str, detail: str) -> None:
    """Append one structured line per event; the log is a courtesy, never a reason to fail."""
    line = json.dumps({
        "at": datetime.fromtimestamp(at, timezone.utc).isoformat(timespec="milliseconds"),
        "event": kind, "profile": name, "detail": detail, "pid": os.getpid(),
    })
    try:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError as exc:
        logger.debug("Could not append to %s: %s", path, exc)


# --- claims ----------------------------------------------------------------------


# (claim file, task) -> [nesting depth, FileLock]: a task may re-enter a
# claim it holds (``restore`` opens the profile it has just claimed)
_claimed: dict[tuple[str, int], list] = {}
# (claim file, task) of every profile a task has a browser open on right now
_open_now: set[tuple[str, int]] = set()


@asynccontextmanager
async def claim_profile(store: ProfileStore, name: str, *, purpose: str = "visit"):
    """Hold the exclusive claim on a profile while its directory is in use.

    Every open, restore, workflow run and maintenance goes through here,
    so a profile is only ever used by one process at a time and a second
    one is told who holds it (:class:`ProfileInUseError`). The claim is
    an operating-system lock: a process that dies releases it at once.
    """
    store.get(name)  # an unknown name fails before anything is touched
    path = store.lock_path(name)
    key = (str(path), id(asyncio.current_task()))
    if key in _claimed:
        _claimed[key][0] += 1
    else:
        lock = FileLock(path, label=f"profile {name!r}")
        lock.acquire(profile=name, purpose=purpose)
        _claimed[key] = [1, lock]
    try:
        yield store.get(name)
    finally:
        _claimed[key][0] -= 1
        if _claimed[key][0] == 0:
            _claimed.pop(key)[1].release()


# --- lifecycle -------------------------------------------------------------------


@asynccontextmanager
async def open_profile(
    store: ProfileStore,
    name: str,
    *,
    reason: str = "visit",
    headless: bool = True,
    timeout_ms: int = 30000,
    browser_type: str = "chromium",
    clock: PageClock | None = None,
):
    """Launch the profile's browser; yields ``(profile, session)``.

    The profile is claimed for the time being (see :func:`claim_profile`)
    and the browser is launched through :func:`launch_profile`, which a
    run that holds its own claim can also call by itself.
    Leaving the block closes the browser, which writes the session back
    to the profile directory. ``clock`` is installed on the first page
    before anything is loaded into it; only a test profile may have one.
    Only the profile's own browser is started - no shared one.
    """
    store.get(name)  # an unknown name fails here, before anything is launched
    async with claim_profile(store, name, purpose=reason):
        async with launch_profile(store, name, reason=reason, headless=headless,
                                  timeout_ms=timeout_ms, browser_type=browser_type,
                                  clock=clock) as opened:
            yield opened


@asynccontextmanager
async def launch_profile(
    store: ProfileStore,
    name: str,
    *,
    reason: str = "visit",
    headless: bool = True,
    timeout_ms: int = 30000,
    browser_type: str = "chromium",
    clock: PageClock | None = None,
):
    """Launch the profile's browser on a claim this task already holds.

    The half under :func:`open_profile`. A run that holds the claim for
    its whole duration (``async with claim_profile(...)``) can close the
    browser and open it again mid-run - a restart - and every open is
    still checked and recorded like any other. Yields
    ``(profile, session)``; leaving the block closes the browser, which
    writes the session back to the profile directory.
    """
    profile = store.get(name)
    if clock is not None and profile.kind != TEST:
        raise ClockNotAuthorizedError(
            f"Simulated time is limited to test profiles, and {name!r} is a live one. "
            f"Create it with: python -m fleet sessions create {name} --test"
        )
    opened = (str(store.lock_path(name)), id(asyncio.current_task()))
    if opened not in _claimed:
        raise RuntimeError(
            f"launch_profile needs the claim on {name!r} held by this task; "
            "use open_profile, or claim_profile around the whole run.")
    if opened in _open_now:
        # Chromium would refuse a second browser on one directory anyway
        raise ProfileInUseError(
            f"Profile {name!r} is already open in this process; close it first.")
    _open_now.add(opened)
    try:
        async with BrowserManager(headless=headless, timeout_ms=timeout_ms,
                                  browser_type=browser_type, shared=False) as manager:
            session = await manager.persistent_session(profile.path, **profile.launch_options)
            profile = store.record_open(profile, reason=reason)
            if clock is not None:
                await clock.install(session.pages[0])
            yield profile, session
    finally:
        _open_now.discard(opened)


async def visit(session: Session, url: str, *, wait_until: str = "domcontentloaded") -> dict:
    """Load ``url`` in the session's page and report what the page says.

    The session's first page is reused, so one profile runs in one tab.
    The result carries the final URL, its origin, the title, ``errors``
    (scripts that threw while the page loaded), ``cookies`` (names and
    remaining lifetime for the page's origin) and ``report`` - the
    page's ``window.sessionReport()`` when it offers one (the bundled
    test site does), else ``None``.
    """
    page = session.pages[0] if session.pages else None
    errors: list[str] = []
    on_error = lambda error: errors.append(str(error))
    if page is not None:
        page.on("pageerror", on_error)
    try:
        page = await session.navigate(url, page=page, wait_until=wait_until)
        result = await page_report(page)
    finally:
        if page is not None:
            page.remove_listener("pageerror", on_error)
    result["origin"] = origin_of(result["url"])
    result["errors"] = errors
    result["cookies"] = await cookies_for(session, result["url"])
    return result


async def cookies_for(session: Session, url: str) -> list[dict]:
    """The session's cookies for ``url``, by name and remaining lifetime
    (``None`` for a session cookie). Values are never included."""
    try:
        cookies = await session.context.cookies(url)
    except Exception as exc:
        logger.debug("Could not read cookies for %s: %s", url, exc)
        return []
    now = time.time()
    summary = []
    for cookie in cookies:
        expires = cookie.get("expires", -1)
        summary.append({
            "name": cookie["name"],
            "expires_in_s": (None if not isinstance(expires, (int, float)) or expires <= 0
                             else round(expires - now, 1)),
        })
    return summary


async def visit_profile(
    store: ProfileStore,
    name: str,
    url: str,
    *,
    age: timedelta | None = None,
    now=None,
    authorized: bool = False,
    headless: bool = True,
) -> dict:
    """Open the profile, load ``url`` once and close it again.

    ``age`` / ``now`` is the simulated page time for that visit
    (:meth:`PageClock.for_visit`); the result carries the clock used.
    """
    profile = store.get(name)
    clock = PageClock.for_visit(
        [url], created_at=profile.created_at, age=age, now=now, authorized=authorized
    )
    async with open_profile(store, name, headless=headless, clock=clock) as (_, session):
        result = await visit(session, url)
    store.record_visits(store.get(name), 1, origins=[result["origin"]])
    return {**result, "clock": clock}


async def page_report(page) -> dict:
    """Final URL, title and the page's own ``sessionReport()`` (or ``None``)."""
    try:
        report = await page.evaluate(
            "() => (typeof window.sessionReport === 'function' ? window.sessionReport() : null)"
        )
    except Exception as exc:
        # the page went away between loading and asking; the visit itself happened
        logger.debug("No session report from %s: %s", page.url, exc)
        report = None
    return {"url": page.url, "title": await page.title(), "report": report}


async def snapshot(store: ProfileStore, name: str, path=None, *, kind: str = "manual",
                   **launch) -> dict:
    """Open the profile and write its cookies and local storage to ``path``.

    The file is Playwright's storage-state format, so a
    ``new_session(storage_state=...)`` and an identity's ``state_path``
    can use it too. It holds session cookies: treat it like a password.
    Without ``path`` the snapshot goes to the store's own
    ``snapshots/<name>/`` directory. Every snapshot is registered, so the
    newest one can be found for a restore.
    """
    async with open_profile(store, name, reason="snapshot", **launch) as (profile, session):
        return await capture_snapshot(store, profile, session, path=path, kind=kind)


async def capture_snapshot(
    store: ProfileStore, profile: Profile, session: Session, *, path=None, kind: str = "auto",
    keep: int | None = None,
) -> dict:
    """Snapshot a profile whose browser is already open (no second launch).

    ``keep`` is how many automatic snapshots of this generation to keep
    (the profile's policy decides when not given); ``0`` keeps them all.
    """
    # Playwright reads local storage only from origins that have a page open
    await show_origins_offline(session.pages[0], profile.origins)
    state = await session.storage_state()
    captured_at = time.time()
    if path is None:
        path = _fresh_path(store.root / "snapshots" / profile.name,
                           f"g{profile.generation}-{captured_at:.0f}.json")
    write_state(path, state, {
        "captured_at": captured_at,
        "session_started_at": profile.created_at,
        "profile": profile.name,
    })
    record = store.record_snapshot(
        profile, path, captured_at=captured_at,
        cookies=len(state["cookies"]), origins=len(state["origins"]), kind=kind,
    )
    keep = profile.policy.get("keep_snapshots", 3) if keep is None else keep
    pruned = store.prune_snapshots(profile.name, keep=keep, generation=profile.generation)
    return {"path": record["path"], "cookies": record["cookies"],
            "origins": record["origins"], "kind": kind, "pruned": pruned}


async def restore(
    store: ProfileStore, name: str, state_path, *, age: timedelta = timedelta(0), **launch
) -> dict:
    """Replace the profile's state with a storage-state file.

    The profile is claimed, then the directory is emptied, so afterwards
    it holds exactly the file's content and a test can return to this
    state as often as it likes.

    ``age`` says how much of the cookies' lifetime has passed since the
    state was captured: every expiry moves closer by that much and
    cookies whose time ran out are left out, as the browser would drop
    them. The profile's session start becomes the captured session's, so
    a later ``open --age`` counts from there.
    """
    store.get(name)
    state, note = load_state(state_path)     # a bad file fails before anything is touched
    cookies, expired = aged_cookies(state["cookies"], age)
    async with claim_profile(store, name, purpose="restore") as profile:
        await wipe(profile)
        async with open_profile(store, name, reason="restore", **launch) as (_, session):
            page = session.pages[0]
            if cookies:
                await session.context.add_cookies(cookies)
            await show_origins_offline(page, state["origins"], items=True)
    started = note.get("session_started_at")
    store.set_created_at(
        name, float(started) if isinstance(started, (int, float)) else time.time()
    )
    store.set_origins(name, [origin["origin"] for origin in state["origins"]])
    store.record_restore(name)
    store.event(name, "restore", f"{state_path}" + (f", cookies aged by {format_duration(age)}"
                                                     if age else ""))
    return {"cookies": len(cookies), "expired": expired,
            "origins": len(state["origins"]), "age": age}


async def show_origins_offline(page, origins, *, items: bool = False) -> None:
    """Give the browser a page for each origin without asking the origin for anything.

    A page may only touch an origin's storage once it shows a document of
    that origin, and Playwright reads local storage only from origins
    that have a page open. So one document per origin is loaded - served
    by the tool through request interception, so no request leaves this
    machine. With ``items`` the origin's local storage is written from
    each entry's ``localStorage`` list; without it the page only gives
    access to what the profile already holds. The trace this leaves in a
    profile is one history entry per origin.
    """
    # an origin is given as a plain string (the profile's own list) or as
    # a storage-state entry with a "localStorage" list
    wanted = [(o if isinstance(o, str) else o.get("origin"), None if isinstance(o, str) else o)
              for o in origins]
    wanted = [(origin, entry) for origin, entry in wanted if origin]
    if not wanted:
        return

    async def answer_locally(route):
        await route.fulfill(status=200, content_type="text/html", body=_OFFLINE_PAGE)

    await page.route("**/*", answer_locally)
    try:
        for origin, entry in wanted:
            await page.goto(origin + "/", wait_until="domcontentloaded")
            if items:
                values = {item["name"]: item["value"] for item in entry.get("localStorage", [])}
                if values:
                    await page.evaluate(
                        "values => { for (const [key, value] of Object.entries(values)) "
                        "localStorage.setItem(key, value); }",
                        values,
                    )
            logger.info("Origin %s shown a local page (nothing requested).", origin)
    finally:
        await page.unroute("**/*", answer_locally)


async def wipe(profile: Profile) -> None:
    """Empty the profile directory; its record stays. The profile must be claimed."""
    path = Path(profile.path)
    last: OSError | None = None
    for _ in range(WIPE_ATTEMPTS):
        try:
            if path.is_symlink() or (path.exists() and not path.is_dir()):
                path.unlink()         # something that is not a folder sits in its place
            if path.exists():
                for entry in path.iterdir():
                    if entry.is_dir() and not entry.is_symlink():
                        shutil.rmtree(entry)
                    else:
                        entry.unlink()
            path.mkdir(parents=True, exist_ok=True)
            return
        except OSError as exc:
            last = exc  # Windows releases Chromium's files a moment after it exits
            await asyncio.sleep(WIPE_RETRY_S)
    raise ProfileInUseError(
        f"Could not empty {path}: {last}. Close the browser that has this profile open."
    ) from last


def _fresh_path(folder: Path, name: str) -> Path:
    """``folder/name``, or the first ``folder/name-2``, ``-3``... not taken
    (two snapshots can land in the same second)."""
    candidate, serial = folder / name, 1
    while candidate.exists():
        serial += 1
        candidate = folder / f"{folder.joinpath(name).stem}-{serial}.json"
    return candidate


def aged_cookies(cookies, age: timedelta) -> tuple[list[dict], int]:
    """The cookies as they would be after ``age`` passed, and how many expired.

    Every expiry moves back by ``age``; cookies past their time are left
    out (the browser would drop them anyway). Session cookies (no expiry)
    are kept as they are.
    """
    shift = age.total_seconds()
    kept: list[dict] = []
    expired = 0
    now = time.time()
    for cookie in cookies:
        cookie = dict(cookie)
        expires = cookie.get("expires", -1)
        if isinstance(expires, (int, float)) and expires > 0:
            cookie["expires"] = expires - shift
            if cookie["expires"] <= now:
                expired += 1
                continue
        kept.append(cookie)
    return kept, expired


def _state_digest(state: dict) -> str:
    """sha256 over exactly what a browser consumes (cookies and origins),
    canonically serialized - so a tampered or truncated file shows."""
    body = {key: state.get(key) for key in ("cookies", "origins")}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode("utf-8")).hexdigest()


def write_state(path, state: dict, note: dict) -> None:
    """Save a storage state: the note and the state's digest go under one
    extra key Playwright ignores. The write is atomic - a reader never
    sees half a file."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {**state, STATE_NOTE_KEY: note, STATE_DIGEST_KEY: _state_digest(state)}
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.replace(tmp, target)


def load_state(path) -> tuple[dict, dict]:
    """``(state, note)`` from a storage-state file, written here or by Playwright.

    A file this tool wrote carries a digest; one that does not match (a
    truncated or hand-edited file) raises rather than restoring corrupted
    state. Files Playwright wrote elsewhere have no digest and pass.
    """
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"Cannot read state file {path!r}: {exc}") from exc
    if not _is_state(data):
        raise ValueError(
            f"{path!r} is not a storage-state file (it needs 'cookies' and 'origins' lists)."
        )
    wanted = data.get(STATE_DIGEST_KEY)
    if wanted is not None and wanted != _state_digest(data):
        raise ValueError(f"{path!r} failed its integrity check (digest mismatch)")
    return data, data.get(STATE_NOTE_KEY) or {}


def _is_state(data) -> bool:
    if not isinstance(data, dict):
        return False
    cookies, origins = data.get("cookies"), data.get("origins")
    return (isinstance(cookies, list) and all(isinstance(c, dict) for c in cookies)
            and isinstance(origins, list)
            and all(isinstance(o, dict) and isinstance(o.get("origin"), str) for o in origins))


def format_pairs(values: dict) -> str:
    """``{"a": 1, "b": "x"}`` -> ``a=1 b="x"``: a page's report on one line."""
    return " ".join(f"{key}={json.dumps(value)}" for key, value in values.items())


_OFFLINE_PAGE = "<!doctype html><title>state restore</title>"
