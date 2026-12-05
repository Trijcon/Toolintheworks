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

A simulated age starts the page's clock that long after the session began
(:mod:`browser.clock`). It is refused outside test environments and
changes nothing outside the page.
"""

import asyncio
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
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlsplit

from .clock import PageClock, format_duration
from .exceptions import ProfileInUseError, UnknownProfileError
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
#: How long ``wipe`` waits for a directory Chromium has not released yet.
WIPE_ATTEMPTS = 50
WIPE_RETRY_S = 0.1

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
    origins TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS profile_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    profile TEXT NOT NULL,
    at REAL NOT NULL,
    kind TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT ''
);
"""

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def origin_of(url: str) -> str:
    """``https://example.com:8443/a/b?x`` -> ``https://example.com:8443``."""
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


@dataclass
class Profile:
    """One persistent session: its directory, when it began, and its options.

    ``launch_options`` are passed to ``launch_persistent_context`` every
    time (user agent, locale, time zone, viewport, proxy): Chromium does
    not keep those with the profile, so the tool does. ``origins`` are
    the sites the profile was opened on - the ones ``snapshot`` reads.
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

    def age(self, now: float | None = None) -> timedelta:
        """How long ago the session began."""
        return timedelta(seconds=(time.time() if now is None else now) - self.created_at)

    def due_for_renewal(self, now: float | None = None) -> bool:
        """True once the session is older than ``renew_after_s`` (0 = never)."""
        return self.renew_after_s > 0 and self.age(now) >= timedelta(seconds=self.renew_after_s)


def default_root() -> Path:
    """Where profiles live unless a root is given: TOOLINTHEWORKS_PROFILES, else ``profiles/``."""
    return Path(os.environ.get(ROOT_ENV) or DEFAULT_ROOT).expanduser().resolve()


class ProfileStore:
    """The profiles of one directory, recorded in ``<root>/profiles.db``.

    A profile directory holds real sessions - cookies are credentials - so
    the root is private to its user and never committed (the default
    ``profiles/`` is gitignored).
    """

    def __init__(self, root: str | Path | None = None):
        self.root = Path(root).expanduser().resolve() if root is not None else default_root()
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "profiles.db"
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA)
        self._conn.commit()

    def __enter__(self) -> "ProfileStore":
        return self

    def __exit__(self, *exc) -> bool:
        self.close()
        return False

    def close(self) -> None:
        self._conn.close()

    def create(
        self,
        name: str,
        *,
        renew_after_s: float = DEFAULT_RENEW_AFTER_S,
        launch_options: dict | None = None,
    ) -> Profile:
        """Add a profile: a record plus an empty directory under the root."""
        if not _NAME.match(name or ""):
            raise ValueError(
                f"Profile name {name!r} is not usable as a directory name: use up to "
                "64 letters, digits, '.', '_' or '-', starting with a letter or digit."
            )
        if renew_after_s < 0:
            raise ValueError("renew_after_s must be 0 (never) or positive.")
        path = self.root / name
        if path == self.path:
            raise ValueError(f"Profile name {name!r} is reserved.")
        with self._lock:
            if self._row(name) is not None:
                raise ValueError(f"Profile {name!r} already exists.")
            if path.exists() and not path.is_dir():
                raise ValueError(f"{path} exists and is not a directory.")
            path.mkdir(exist_ok=True)
            self._conn.execute(
                "INSERT INTO profiles (name, path, created_at, renew_after_s, launch_options) "
                "VALUES (?, ?, ?, ?, ?)",
                (name, str(path), time.time(), float(renew_after_s),
                 json.dumps(dict(launch_options or {}))),
            )
            self._conn.commit()
            self._event(name, "create", "")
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
            self._conn.commit()
        return profile

    def record_open(self, profile: Profile, *, reason: str = "visit") -> Profile:
        """Note that the profile's browser was launched, and why."""
        now = time.time()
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

    def _row(self, name: str):
        return self._conn.execute("SELECT * FROM profiles WHERE name = ?", (name,)).fetchone()

    def _event(self, name: str, kind: str, detail: str) -> None:
        self._conn.execute(
            "INSERT INTO profile_events (profile, at, kind, detail) VALUES (?, ?, ?, ?)",
            (name, time.time(), kind, detail),
        )
        self._conn.commit()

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
        )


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

    Leaving the block closes the browser, which writes the session back
    to the profile directory. ``clock`` (test environments only) is
    installed on the first page before anything is loaded into it. Only
    the profile's own browser is started - no shared one.
    """
    store.get(name)  # an unknown name fails here, before anything is launched
    async with BrowserManager(headless=headless, timeout_ms=timeout_ms,
                              browser_type=browser_type, shared=False) as manager:
        profile = store.get(name)
        session = await manager.persistent_session(profile.path, **profile.launch_options)
        profile = store.record_open(profile, reason=reason)
        if clock is not None:
            await clock.install(session.pages[0])
        yield profile, session


async def visit(session: Session, url: str, *, wait_until: str = "domcontentloaded") -> dict:
    """Load ``url`` in the session's page and report what the page says.

    The session's first page is reused, so one profile runs in one tab.
    The result carries the final URL, its origin, the title, ``errors``
    (scripts that threw while the page loaded) and ``report`` - the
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
    return result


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


def format_pairs(values: dict) -> str:
    """``{"a": 1, "b": "x"}`` -> ``a=1 b="x"``: a page's report on one line."""
    return " ".join(f"{key}={json.dumps(value)}" for key, value in values.items())


async def snapshot(store: ProfileStore, name: str, path, **launch) -> dict:
    """Write the profile's cookies and local storage to ``path``.

    The file is Playwright's storage-state format, so a
    ``new_session(storage_state=...)`` and an identity's ``state_path``
    can use it too. It holds session cookies: treat it like a password.

    Playwright reads local storage only from origins that have a page
    open, so every origin the profile visited is shown one first - from
    this tool, nothing is requested (:func:`show_origins_offline`).
    """
    profile = store.get(name)
    async with open_profile(store, name, reason="snapshot", **launch) as (profile, session):
        await show_origins_offline(session.pages[0], profile.origins)
        state = await session.storage_state()
    write_state(path, state, {
        "captured_at": time.time(),
        "session_started_at": profile.created_at,
        "profile": profile.name,
    })
    store.event(name, "snapshot", str(path))
    return {"path": str(path), "cookies": len(state["cookies"]), "origins": len(state["origins"])}


async def restore(
    store: ProfileStore, name: str, state_path, *, age: timedelta = timedelta(0), **launch
) -> dict:
    """Replace the profile's state with a storage-state file.

    The directory is emptied first, so afterwards the profile holds
    exactly the file's content and a test can return to this state as
    often as it likes.

    ``age`` says how much of the cookies' lifetime has passed since the
    state was captured: every expiry moves closer by that much and
    cookies whose time ran out are left out, as the browser would drop
    them. The profile's session start becomes the captured session's, so
    a later ``open --age`` counts from there.
    """
    profile = store.get(name)
    state, note = load_state(state_path)
    cookies, expired = aged_cookies(state["cookies"], age)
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
    """Empty the profile directory; its record stays. The browser must be closed."""
    path = Path(profile.path)
    last: OSError | None = None
    for _ in range(WIPE_ATTEMPTS):
        try:
            if path.exists():
                for entry in path.iterdir():
                    if entry.is_dir() and not entry.is_symlink():
                        shutil.rmtree(entry)
                    else:
                        entry.unlink()
            return
        except OSError as exc:
            last = exc  # Windows releases Chromium's files a moment after it exits
            await asyncio.sleep(WIPE_RETRY_S)
    raise ProfileInUseError(
        f"Could not empty {path}: {last}. Close the browser that has this profile open."
    ) from last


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


def write_state(path, state: dict, note: dict) -> None:
    """Save a storage state; ``note`` goes under one extra key Playwright ignores."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({**state, STATE_NOTE_KEY: note}, indent=2), encoding="utf-8")


def load_state(path) -> tuple[dict, dict]:
    """``(state, note)`` from a storage-state file, written here or by Playwright."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"Cannot read state file {path!r}: {exc}") from exc
    if not _is_state(data):
        raise ValueError(
            f"{path!r} is not a storage-state file (it needs 'cookies' and 'origins' lists)."
        )
    return data, data.get(STATE_NOTE_KEY) or {}


def _is_state(data) -> bool:
    if not isinstance(data, dict):
        return False
    cookies, origins = data.get("cookies"), data.get("origins")
    return (isinstance(cookies, list) and all(isinstance(c, dict) for c in cookies)
            and isinstance(origins, list)
            and all(isinstance(o, dict) and isinstance(o.get("origin"), str) for o in origins))


_OFFLINE_PAGE = "<!doctype html><title>state restore</title>"
