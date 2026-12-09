"""The session manager: one process that keeps a set of profiles healthy.

Configured once - a TOML file listing the profiles to keep - the manager
creates the profiles that are missing, opens each one when its
maintenance is due, checks that it is healthy, snapshots it, restores or
rebuilds it when it is not, and retires it when its lifetime is over.

It keeps no state of its own: everything lives in the profile store. A
restart (of the manager or of the machine) therefore continues where the
previous run stopped, and a profile that was mid-maintenance when the
process died is checked first thing. Profiles are claimed while in use
(browser.locks), so several can be maintained at once without touching
each other, and the command line or a workflow can still open a profile
the manager is not using at that moment.

Simulated time never appears here: the manager only works on live
profiles, and a PageClock only works on test ones.

    python -m fleet sessions manage --init                # writes sessions.toml
    python -m fleet sessions manage --config sessions.toml
"""

import asyncio
import logging
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from .clock import parse_duration
from .exceptions import (
    BrowserError,
    NavigationError,
    ProfileInUseError,
    UnknownProfileError,
)
from .locks import FileLock
from .profiles import (
    ACTIVE,
    LIVE,
    MAINTAINING,
    RETIRED,
    Profile,
    ProfileStore,
    capture_snapshot,
    claim_profile,
    format_duration,
    open_profile,
    proxy_option,
    restore,
    valid_name,
    visit,
    wipe,
)

logger = logging.getLogger(__name__)

ON_UNHEALTHY = ("restore", "recreate", "retire", "ignore")

#: The rules a profile gets when nothing else is configured.
DEFAULT_POLICY = {
    "maintain_every_s": 6 * 3600.0,        # open it, check it, snapshot it
    "expires_after_s": 30 * 86400.0,       # retire the session at this age
    "renew_after_s": 7 * 86400.0,          # report "due for renewal" from this age
    "snapshot_every": 1,                   # snapshot after every N good maintenances
    "keep_snapshots": 3,                   # automatic snapshots kept per profile
    "on_unhealthy": "restore",
    "replace_on_retire": True,
    "open_attempts": 2,                    # tries to open it before a failed open counts
}

# how long to wait before opening a profile again after it did not start
OPEN_RETRY_S = 1.0

# configuration key -> policy key, for the settings written as durations
_DURATION_KEYS = {
    "maintain_every": "maintain_every_s",
    "expires_after": "expires_after_s",
    "renew_after": "renew_after_s",
}
_COUNT_KEYS = ("snapshot_every", "keep_snapshots", "open_attempts")
_MINIMUM = {"snapshot_every": 0, "keep_snapshots": 0, "open_attempts": 1}

STARTER_CONFIG = """# Session manager configuration.
# Created by:  python -m fleet sessions manage --init
# Run with:    python -m fleet sessions manage --config sessions.toml
# (inside tmux on a server, so it keeps running after you disconnect)

# Where profiles live (default: profiles/, or TOOLINTHEWORKS_PROFILES).
# root = "profiles"
# How often the manager looks for due maintenance, and how many browsers
# it opens at once.
poll_interval_s = 30
concurrency = 2

# Every profile below gets these rules unless it says otherwise.
# Durations are written like 30m, 6h, 30d; "never" switches a rule off.
[defaults]
maintain_every = "6h"        # open the profile, check it, snapshot it
expires_after = "30d"        # retire the session at this age
renew_after = "7d"           # report "due for renewal" from this age
snapshot_every = 1           # snapshot after every N good maintenances (0 = never)
keep_snapshots = 3           # automatic snapshots to keep per profile (0 = all)
open_attempts = 2            # tries to open the profile before a failed open counts
on_unhealthy = "restore"     # restore | recreate | retire | ignore
replace_on_retire = true     # a retired profile continues as a fresh session

# The profiles to keep: one [[profiles]] block per profile.
[[profiles]]
name = "main"

[profiles.launch]
# locale = "en-US"
# timezone_id = "America/New_York"
# viewport = { width = 1280, height = 720 }
# proxy = "http://user:pass@host:port"

[profiles.health]
# A page that must load while the session is open. Without it, "the
# browser starts on the profile" is the whole check.
# url = "https://example.com/account"
# What the page's window.sessionReport() must contain (optional).
# [profiles.health.expect]
# token = "valid"
"""


def _seconds(value, key: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{key} must be a duration such as '6h', or a number of seconds.")
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        if value.strip().lower() == "never":
            return 0.0
        return parse_duration(value).total_seconds()
    raise ValueError(f"{key} must be a duration such as '6h', or a number of seconds.")


def policy_from(raw: dict) -> dict:
    """The rules named in ``raw`` (configuration keys), or ``{}``."""
    known = set(_DURATION_KEYS) | set(_COUNT_KEYS) | {"on_unhealthy", "replace_on_retire"}
    unknown = sorted(set(raw) - known)
    if unknown:
        raise ValueError(f"Unknown policy setting(s): {', '.join(unknown)}.")
    policy: dict = {}
    for key, target in _DURATION_KEYS.items():
        if key in raw:
            policy[target] = _seconds(raw[key], key)
    for key in _COUNT_KEYS:
        if key in raw:
            value = raw[key]
            least = _MINIMUM[key]
            if isinstance(value, bool) or not isinstance(value, int) or value < least:
                raise ValueError(f"{key} must be a whole number, {least} or more.")
            policy[key] = value
    if "on_unhealthy" in raw:
        if raw["on_unhealthy"] not in ON_UNHEALTHY:
            raise ValueError(f"on_unhealthy must be one of {', '.join(ON_UNHEALTHY)}.")
        policy["on_unhealthy"] = raw["on_unhealthy"]
    if "replace_on_retire" in raw:
        if not isinstance(raw["replace_on_retire"], bool):
            raise ValueError("replace_on_retire must be true or false.")
        policy["replace_on_retire"] = raw["replace_on_retire"]
    return policy


@dataclass(frozen=True)
class ProfileSpec:
    """One profile the manager has to keep, with its rules."""

    name: str
    policy: dict = field(default_factory=dict)
    launch: dict = field(default_factory=dict)
    health_url: str = ""
    health_expect: dict = field(default_factory=dict)


@dataclass(frozen=True)
class ManagerConfig:
    """What the manager has to do, and how often."""

    root: str | None = None
    poll_interval_s: float = 30.0
    concurrency: int = 2
    profiles: tuple = ()


def load_config(path) -> ManagerConfig:
    """Read the manager's configuration (TOML); every mistake is named."""
    try:
        with open(path, "rb") as handle:
            data = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(f"Cannot read the session configuration {path}: {exc}") from exc
    unknown = sorted(set(data) - {"root", "poll_interval_s", "concurrency", "defaults", "profiles"})
    if unknown:
        raise ValueError(f"Unknown setting(s) in {path}: {', '.join(unknown)}.")

    poll = float(data.get("poll_interval_s", 30.0))
    concurrency = int(data.get("concurrency", 2))
    if poll < 0.1:
        raise ValueError("poll_interval_s must be at least 0.1.")
    if concurrency < 1:
        raise ValueError("concurrency must be at least 1.")

    defaults = {**DEFAULT_POLICY, **policy_from(data.get("defaults", {}))}
    specs, seen = [], set()
    for raw in data.get("profiles", []):
        name = raw.get("name", "")
        if not valid_name(name):
            raise ValueError(f"Profile name {name!r} is not usable as a directory name.")
        if name in seen:
            raise ValueError(f"Profile {name!r} is listed twice.")
        seen.add(name)
        launch = dict(raw.get("launch", {}))
        if isinstance(launch.get("proxy"), str):
            launch["proxy"] = proxy_option(launch["proxy"])
        health = raw.get("health", {})
        url = health.get("url", "")
        if url and (urlsplit(url).scheme not in ("http", "https") or not urlsplit(url).netloc):
            raise ValueError(f"health.url of {name!r} must be an absolute http(s) URL.")
        specs.append(ProfileSpec(
            name=name,
            policy={**defaults, **policy_from(raw.get("policy", {}))},
            launch=launch,
            health_url=url,
            health_expect=dict(health.get("expect", {})),
        ))
    return ManagerConfig(root=data.get("root"), poll_interval_s=poll, concurrency=concurrency,
                         profiles=tuple(specs))


def write_starter_config(path) -> Path:
    """Write the commented starter configuration (never over one that exists)."""
    target = Path(path)
    if target.exists():
        raise ValueError(f"{target} already exists; edit it instead.")
    target.write_text(STARTER_CONFIG, encoding="utf-8")
    return target


async def check_health(session, spec: ProfileSpec) -> dict:
    """Is the open session healthy? ``ok`` and a ``reason`` say which.

    Without a health page the check is that the browser started on the
    profile. With one, the page has to load and - if ``expect`` is set -
    its ``window.sessionReport()`` has to contain those values.
    """
    if not spec.health_url:
        return {"ok": True, "reason": "the browser started on the profile"}
    try:
        result = await visit(session, spec.health_url)
    except NavigationError as exc:
        return {"ok": False, "reason": f"the health page did not load ({_cause(exc) or exc})"}
    report = result["report"]
    if spec.health_expect:
        if not isinstance(report, dict):
            return {"ok": False, "reason": "the health page offers no sessionReport() to check"}
        differing = {key: [report.get(key), wanted]
                     for key, wanted in spec.health_expect.items() if report.get(key) != wanted}
        if differing:
            return {"ok": False, "reason": f"session report differs (got, wanted): {differing}"}
    return {"ok": True, "reason": "the health page loaded", "origin": result["origin"],
            "report": report if isinstance(report, dict) else None}


def _cause(exc: Exception) -> str:
    """The first line of what the browser reported underneath an error."""
    cause = exc.__cause__
    text = str(cause if cause is not None else exc).strip().splitlines()
    return text[0][:200] if text else ""


class SessionManager:
    """Keeps the configured profiles healthy.

    :meth:`run_once` is one round (create what is missing, retire what
    expired, maintain what is due); :meth:`run_forever` repeats it on the
    configured interval. ``now`` and ``sleep`` can be replaced, so a
    test can move time instead of waiting; durations are always measured
    with ``monotonic``, so they stay true whatever the clock does.
    """

    def __init__(
        self,
        store: ProfileStore,
        config: ManagerConfig,
        *,
        headless: bool = True,
        concurrency: int | None = None,
        now=time.time,
        sleep=asyncio.sleep,
        say=None,
        monotonic=time.monotonic,
    ):
        self.store = store
        self.config = config
        self.headless = headless
        self.concurrency = max(1, int(concurrency or config.concurrency))
        self.now = now                    # decides what is due
        store.now = now                   # ...and stamps the record
        self.sleep = sleep
        self.open_retry_s = OPEN_RETRY_S  # between two tries to open a profile
        self.monotonic = monotonic        # measures how long things took
        self._say = say or (lambda line: None)
        self._specs = {spec.name: spec for spec in config.profiles}
        self._stopped = False

    # --- one round ---

    def reconcile(self) -> dict:
        """Make the store match the configuration: create the profiles that
        are missing and bring everyone's rules up to date."""
        created, updated = [], []
        for spec in self.config.profiles:
            try:
                profile = self.store.get(spec.name)
            except UnknownProfileError:
                self.store.create(
                    spec.name, renew_after_s=spec.policy["renew_after_s"],
                    launch_options=spec.launch, policy=spec.policy,
                    detail="listed in the configuration",
                )
                created.append(spec.name)
                continue
            if profile.kind != LIVE:
                raise ValueError(
                    f"Profile {spec.name!r} is a test profile; the session manager "
                    "only runs live profiles.")
            if (profile.launch_options != spec.launch or profile.policy != spec.policy
                    or profile.renew_after_s != spec.policy["renew_after_s"]):
                self.store.set_policy(spec.name, spec.policy, launch_options=spec.launch)
                self.store.event(spec.name, "policy", "updated from the configuration")
                updated.append(spec.name)
            if profile.status == RETIRED and spec.policy.get("replace_on_retire", True):
                # retired earlier without a replacement, and the rules now ask for one
                self.store.retire(spec.name, replace=True)
                created.append(spec.name)
        return {"created": created, "updated": updated}

    def recover(self) -> list:
        """Profiles a previous manager left in the middle of a maintenance.

        They stay marked as such, which makes them due at once; nothing
        else is needed for the restart to pick them up.
        """
        interrupted = [p.name for p in self.store.list() if p.status == MAINTAINING]
        for name in interrupted:
            self.store.event(name, "interrupted",
                             "found mid-maintenance at start; checking it first")
            self._say(f"[sessions] {name}: a maintenance was interrupted - checking it now")
        return interrupted

    def manages(self, profile: Profile) -> bool:
        return profile.kind == LIVE and profile.name in self._specs

    def due(self, profile: Profile) -> bool:
        """Maintenance is due when none has finished yet, or the interval
        passed, or the profile is marked as mid-maintenance."""
        if profile.status == MAINTAINING:
            return True
        if profile.last_maintenance_at is None:
            return True
        interval = profile.policy.get("maintain_every_s", 0.0)
        return interval > 0 and self.now() - profile.last_maintenance_at >= interval

    def expired(self, profile: Profile) -> bool:
        """The session has reached the end of its configured lifetime."""
        limit = profile.policy.get("expires_after_s", 0.0)
        return limit > 0 and profile.age(self.now()).total_seconds() >= limit

    async def run_once(self, *, trigger: str = "schedule") -> list:
        """One round: reconcile, recover, retire what expired, maintain what is due."""
        changes = self.reconcile()
        for name in changes["created"]:
            self._say(f"[sessions] created {name} (listed in the configuration)")
        for name in changes["updated"]:
            self._say(f"[sessions] {name}: rules brought up to date")
        self.recover()

        results = []
        for profile in self.store.list():
            if self.manages(profile) and profile.status == ACTIVE and self.expired(profile):
                try:
                    results.append(await self.retire(profile, trigger=trigger))
                except ProfileInUseError as exc:
                    self._say(f"[sessions] {profile.name}: retirement postponed - {exc}")

        due = [p for p in self.store.list()
               if self.manages(p) and p.status != RETIRED and self.due(p)]
        gate = asyncio.Semaphore(self.concurrency)
        maintained = await asyncio.gather(*(self._limited(gate, p, trigger) for p in due))
        return results + list(maintained)

    async def _limited(self, gate: asyncio.Semaphore, profile: Profile, trigger: str) -> dict:
        async with gate:
            return await self.maintain(profile, trigger=trigger)

    # --- maintenance ---

    async def maintain(self, profile: Profile, *, trigger: str) -> dict:
        """Open the profile, check it, snapshot it - and put it right when
        it is not healthy. Every run is written to the ledger."""
        spec = self._specs[profile.name]
        started = self.monotonic()
        outcome = {"profile": profile.name, "trigger": trigger, "health": "unhealthy",
                   "action": "", "error": ""}
        self.store.set_status(profile.name, MAINTAINING)
        health, failure = None, None
        try:
            try:
                async def keep(session, found, attempt):
                    outcome["health"] = "ok"
                    if attempt > 1:
                        outcome["action"] = f"opened on attempt {attempt}"
                    if found.get("origin"):
                        # loading the health page was a real visit: it is on record
                        store_recorded = self.store.record_visits(
                            self.store.get(profile.name), 1, origins=[found["origin"]])
                        outcome["visits"] = store_recorded.visits
                    saved = await self._snapshot_if_due(profile, session)
                    if saved:
                        outcome["action"] = (f"{outcome['action']}; {saved}"
                                             if outcome["action"] else saved)

                health, failure = await self._open_checked(
                    profile, f"maintain:{trigger}", when_open=keep)
            except ProfileInUseError as exc:
                outcome.update(health="skipped", error=str(exc))
            if outcome["health"] != "skipped" and (failure is not None or not health["ok"]):
                # the browser is closed by now, so the directory can be worked on
                outcome["error"] = _cause(failure) if failure is not None else health["reason"]
                try:
                    outcome["action"] = await self._recover_unhealthy(profile, spec)
                except ProfileInUseError as exc:
                    outcome["action"] = "recovery postponed"
                    outcome["error"] += f"; {exc}"
                except BrowserError as exc:
                    outcome["action"] = "recovery failed"
                    outcome["error"] += f"; recovery failed: {_cause(exc) or exc}"
        except Exception as exc:            # a bug here must not strand the profile
            outcome.update(health="error", action="", error=f"{type(exc).__name__}: {exc}")
            logger.exception("Maintenance of %s failed.", profile.name)
        duration_ms = (self.monotonic() - started) * 1000
        saved = self.store.record_maintenance(
            profile, duration_ms=duration_ms, trigger=trigger, health=outcome["health"],
            action=outcome["action"], error=outcome["error"],
            count=outcome["action"] != "retired",
        )
        outcome["duration_ms"] = round(duration_ms)
        outcome["generation"] = saved.generation
        self._say(_summary(outcome))
        return outcome

    async def _open_checked(self, profile: Profile, reason: str, *, when_open=None):
        """Open the profile and check it; ``(health, failure)``.

        A start that fails is tried ``open_attempts`` times before it
        counts, because one bad start is often transient - Chromium
        quarantines a damaged file and starts again - and recovering a
        profile that would have started costs it everything since its
        last snapshot. ``when_open(session, health, attempt)`` runs while
        a healthy browser is still open (the snapshot is taken there).
        """
        attempts = max(1, int(profile.policy.get("open_attempts",
                                                 DEFAULT_POLICY["open_attempts"])))
        failure = None
        for attempt in range(1, attempts + 1):
            try:
                async with open_profile(self.store, profile.name, reason=reason,
                                        headless=self.headless) as (_, session):
                    health = await check_health(session, self._specs[profile.name])
                    if health["ok"] and when_open is not None:
                        await when_open(session, health, attempt)
                return health, None
            except ProfileInUseError:
                raise
            except BrowserError as exc:
                failure = exc         # the browser did not start on the profile, or went away
                logger.warning("%s did not open (try %d of %d): %s", profile.name, attempt,
                               attempts, _cause(exc) or exc)
                if attempt < attempts:
                    await self.sleep(self.open_retry_s)
        return None, failure

    async def _snapshot_if_due(self, profile: Profile, session) -> str:
        """Snapshot per policy: after every N good maintenances, and always
        the first time, so there is something to restore from."""
        every = profile.policy.get("snapshot_every", 0)
        if not every:
            return ""
        newest = self.store.latest_snapshot(profile.name, generation=profile.generation,
                                            kind="auto")
        if newest is not None and (profile.maintenances + 1) % every:
            return ""
        saved = await capture_snapshot(
            self.store, self.store.get(profile.name), session, kind="auto",
            keep=profile.policy.get("keep_snapshots", 3),
        )
        return f"snapshot {Path(saved['path']).name}"

    async def _recover_unhealthy(self, profile: Profile, spec: ProfileSpec) -> str:
        """Put an unhealthy profile right, by its rules: restore the newest
        snapshot, rebuild it from nothing, retire it, or leave it."""
        mode = profile.policy.get("on_unhealthy", "restore")
        if mode == "ignore":
            return "left as it is (on unhealthy: ignore)"
        if mode == "retire":
            await self.retire(profile, trigger="unhealthy")
            return "retired"
        newest = self.store.latest_snapshot(profile.name, generation=profile.generation)
        restored = False
        rebuilt_note = ""
        if mode == "restore" and newest is not None:
            try:
                await restore(self.store, profile.name, newest["path"])
            except ValueError as exc:
                # the snapshot itself is broken (truncated, digest mismatch):
                # it must not become the profile's next state - rebuild instead
                rebuilt_note = f" (its snapshot failed validation: {exc})"
                logger.warning("Snapshot of %s failed validation (%s); rebuilding.",
                               profile.name, exc)
            else:
                action = "restored"
                restored = True
        else:
            rebuilt_note = " (no snapshot to restore)"
        if not restored:
            async with claim_profile(self.store, profile.name, purpose="rebuild"):
                await wipe(profile)
            action = "rebuilt" + ("" if mode == "recreate" else rebuilt_note)
        # a check afterwards says whether that helped
        try:
            again, failed = await self._open_checked(profile, f"check after {action}")
        except BrowserError as exc:
            again, failed = {"ok": False}, exc
        if failed is not None:
            again = {"ok": False, "reason": _cause(failed) or str(failed)}
        if again["ok"]:
            return action
        logger.warning("%s is still unhealthy after it was %s: %s",
                       profile.name, action, again["reason"])
        return f"{action}, still unhealthy: {again['reason']}"

    async def retire(self, profile: Profile, *, trigger: str) -> dict:
        """End the profile's session: save its last state, empty the
        directory, and - by its rules - continue as a fresh generation."""
        policy = profile.policy
        replace = bool(policy.get("replace_on_retire", True))
        note = ""
        async with claim_profile(self.store, profile.name, purpose="retire"):
            if policy.get("snapshot_every", 0) and profile.opens:
                try:
                    async with open_profile(self.store, profile.name, reason="retire",
                                            headless=self.headless) as (current, session):
                        saved = await capture_snapshot(
                            self.store, current, session, kind="retirement",
                            keep=policy.get("keep_snapshots", 3),
                        )
                    note = f"last state in {Path(saved['path']).name}"
                except BrowserError as exc:
                    note = f"no last snapshot ({_cause(exc) or exc})"
            await wipe(profile)
        self.store.record_maintenance(profile, duration_ms=0.0, trigger=trigger,
                                      health="retired", action="retired", count=False)
        saved = self.store.retire(profile.name, replace=replace)
        age = format_duration(profile.age(self.now()))
        if replace:
            self._say(f"[sessions] {profile.name}: session {age} old ({trigger}) - retired "
                      f"generation {profile.generation}, continuing as generation {saved.generation}"
                      + (f", {note}" if note else ""))
        else:
            self._say(f"[sessions] {profile.name}: session {age} old ({trigger}) - retired"
                      + (f", {note}" if note else ""))
        return {"profile": profile.name, "trigger": trigger, "health": "retired",
                "action": "retired", "error": "", "generation": saved.generation,
                "generation_before": profile.generation, "note": note}

    # --- the loop ---

    def stop(self) -> None:
        self._stopped = True

    async def run_forever(self) -> None:
        """Claim this profile root (one manager per root) and look for due
        work on the configured interval until :meth:`stop`."""
        lock = FileLock(self.store.manager_lock_path,
                        label=f"the session manager for {self.store.root}")
        lock.acquire(purpose="session manager")
        try:
            self._say(f"[sessions] managing {len(self._specs)} profile(s) in {self.store.root}: "
                      f"every {self.config.poll_interval_s:g}s, "
                      f"{self.concurrency} browser(s) at a time")
            trigger = "startup"
            while not self._stopped:
                try:
                    await self.run_once(trigger=trigger)
                except Exception:
                    logger.exception("A maintenance round failed; the next one starts as scheduled.")
                    self._say("[sessions] a maintenance round failed - see the log; "
                              "the next round starts as scheduled")
                trigger = "schedule"
                if not self._stopped:
                    await self.sleep(self.config.poll_interval_s)
        finally:
            lock.release()


def _summary(outcome: dict) -> str:
    line = (f"[sessions] {outcome['profile']}: {outcome['trigger']}: {outcome['health']} "
            f"in {outcome['duration_ms']} ms")
    if outcome["action"]:
        line += f" ({outcome['action']})"
    if outcome["error"] and outcome["health"] != "ok":
        line += f" - {outcome['error']}"
    return line
