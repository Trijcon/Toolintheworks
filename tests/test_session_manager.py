"""Tests for the session manager: the rules, the schedule and the
recovery, with a fake browser and a clock the test moves.

That profiles really survive browser restarts and corrupt directories is
checked against a real browser in test_sessions_live.py.
"""

import asyncio
import json
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

import browser.session_manager as session_manager
from browser.exceptions import NavigationError, ProfileInUseError
from browser.locks import FileLock
from browser.profiles import (
    ACTIVE,
    LIVE,
    MAINTAINING,
    RETIRED,
    TEST,
    ProfileStore,
)
from browser.session_manager import (
    DEFAULT_POLICY,
    ManagerConfig,
    ProfileSpec,
    SessionManager,
    check_health,
    load_config,
    policy_from,
    write_starter_config,
)
from fakes import FakePlaywrightHandle

HEALTH = "http://127.0.0.1:8000/"
ORIGIN = "http://127.0.0.1:8000"
GOOD = {"title": "ok", "report": {"token": "valid", "returning": True}, "origin": ORIGIN,
        "errors": [], "cookies": []}


class Clock:
    """Time the test moves: the wall clock decides what is due, the
    monotonic one measures how long things took."""

    def __init__(self):
        self.wall = time.time()          # anchored to the real now: the store notes real time
        self.ticks = 0.0

    def now(self) -> float:
        return self.wall

    def monotonic(self) -> float:
        return self.ticks

    def advance(self, seconds: float) -> None:
        self.wall += seconds
        self.ticks += seconds


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def fake_playwright(monkeypatch) -> FakePlaywrightHandle:
    handle = FakePlaywrightHandle()
    monkeypatch.setattr("browser.manager.async_playwright", lambda: handle)
    return handle


@pytest.fixture
def store(tmp_path) -> ProfileStore:
    with ProfileStore(tmp_path / "profiles") as store:
        yield store


@pytest.fixture
def visits(monkeypatch):
    """Script what the health page says, call by call (a good page by default)."""
    script: list = []

    async def fake_visit(session, url, **kwargs):
        step = script.pop(0) if script else GOOD
        if isinstance(step, Exception):
            raise step
        return {**step, "url": url}

    monkeypatch.setattr(session_manager, "visit", fake_visit)
    return script


def config(*names, policy=None, health_expect=None, concurrency=2, poll=30.0) -> ManagerConfig:
    rules = {**DEFAULT_POLICY, "maintain_every_s": 3600.0, **(policy or {})}
    return ManagerConfig(poll_interval_s=poll, concurrency=concurrency, profiles=tuple(
        ProfileSpec(name=name, policy=rules, launch={"locale": "en-US"}, health_url=HEALTH,
                    health_expect=health_expect or {})
        for name in names))


def manager(store, clock, cfg, **kwargs) -> SessionManager:
    return SessionManager(store, cfg, now=clock.now, monotonic=clock.monotonic,
                          say=lambda line: None, **kwargs)


def round(manager) -> list:
    return asyncio.run(manager.run_once())


def events(store, name):
    return [(event["kind"], event["detail"]) for event in store.events(name)]


def claim_is_free(lock_path) -> bool:
    lock = FileLock(lock_path)
    lock.acquire()
    lock.release()
    return True


# --- creating profiles and keeping their rules current ---------------------------


def test_missing_profiles_are_created_with_their_rules(store, clock):
    changes = manager(store, clock, config("a", "b")).reconcile()

    assert changes == {"created": ["a", "b"], "updated": []}
    for name in ("a", "b"):
        profile = store.get(name)
        assert (store.root / name).is_dir()
        assert profile.kind == LIVE and profile.status == ACTIVE
        assert profile.policy["maintain_every_s"] == 3600.0
        assert profile.launch_options == {"locale": "en-US"}
        assert ("create", "listed in the configuration") in events(store, name)
    assert manager(store, clock, config("a", "b")).reconcile() == {"created": [], "updated": []}


def test_changed_rules_are_applied_to_existing_profiles(store, clock):
    manager(store, clock, config("a")).reconcile()

    stricter = config("a", policy={"expires_after_s": 60.0, "keep_snapshots": 9})
    changes = manager(store, clock, stricter).reconcile()

    assert changes == {"created": [], "updated": ["a"]}
    assert store.get("a").policy["expires_after_s"] == 60.0
    assert ("policy", "updated from the configuration") in events(store, "a")


def test_a_test_profile_is_never_managed(store, clock):
    store.create("t", kind=TEST)

    with pytest.raises(ValueError, match="test profile"):
        manager(store, clock, config("t")).reconcile()


def test_a_retired_profile_the_configuration_still_lists_comes_back(store, clock):
    store.create("a")
    store.retire("a", replace=False)

    changes = manager(store, clock, config("a")).reconcile()

    assert changes["created"] == ["a"]
    assert store.get("a").status == ACTIVE and store.get("a").generation == 2


# --- the schedule ----------------------------------------------------------------


def test_the_first_round_maintains_every_profile_and_snapshots_it(fake_playwright, store,
                                                                   clock, visits):
    results = round(manager(store, clock, config("a", "b", "c")))

    assert [(r["profile"], r["health"]) for r in results] == [("a", "ok"), ("b", "ok"), ("c", "ok")]
    assert all(r["action"].startswith("snapshot g1-") for r in results)
    for name in ("a", "b", "c"):
        profile = store.get(name)
        assert profile.status == ACTIVE
        assert (profile.maintenances, profile.failures) == (1, 0)
        assert profile.last_maintenance_at is not None
        snaps = store.snapshots(name)
        assert len(snaps) == 1 and snaps[0]["kind"] == "auto"
        assert Path(snaps[0]["path"]).exists()
    # each profile is its own directory and its own browser
    launched = {path for path, _ in fake_playwright.playwright.chromium.persistent_calls}
    assert launched == {str(store.root / name) for name in ("a", "b", "c")}
    # claimed while open, free again afterwards
    assert all(claim_is_free(store.lock_path(name)) for name in ("a", "b", "c"))
    # the manager never moves a clock
    for context in fake_playwright.playwright.chromium.persistent_contexts:
        assert context.pages[0].clock.installs == []


def test_maintenance_is_due_once_the_interval_has_passed(fake_playwright, store, clock, visits):
    m = manager(store, clock, config("a"))
    round(m)

    clock.advance(3599)
    assert round(m) == []
    clock.advance(2)
    results = round(m)

    assert [(r["profile"], r["trigger"]) for r in results] == [("a", "schedule")]
    assert store.get("a").maintenances == 2


def test_never_turns_the_schedule_off(fake_playwright, store, clock, visits):
    m = manager(store, clock, config("a", policy={"maintain_every_s": 0.0,
                                                  "expires_after_s": 0.0}))
    round(m)

    clock.advance(400 * 86400)
    assert round(m) == []


def test_snapshots_follow_the_policy_and_the_oldest_are_pruned(fake_playwright, store, clock,
                                                               visits):
    m = manager(store, clock, config("a", policy={"snapshot_every": 2, "keep_snapshots": 2}))
    round(m)                                  # the first good maintenance always snapshots
    assert len(store.snapshots("a")) == 1
    for _ in range(4):
        clock.advance(3601)
        round(m)

    # five good maintenances -> snapshots after the 1st, 2nd and 4th -> the newest two kept
    assert [snap["kind"] for snap in store.snapshots("a")] == ["auto", "auto"]
    folder = store.root / "snapshots" / "a"
    assert len(list(folder.glob("*.json"))) == 2       # the pruned file is gone from disk too
    assert all(Path(snap["path"]).exists() for snap in store.snapshots("a"))


def test_snapshots_taken_by_hand_are_never_pruned(fake_playwright, store, clock, visits):
    from browser.profiles import snapshot

    m = manager(store, clock, config("a", policy={"keep_snapshots": 1}))
    round(m)
    asyncio.run(snapshot(store, "a", store.root / "by-hand.json"))
    clock.advance(3601)
    round(m)

    kinds = sorted(snap["kind"] for snap in store.snapshots("a"))
    assert kinds == ["auto", "manual"]
    assert (store.root / "by-hand.json").exists()


def test_loading_the_health_page_is_recorded_as_a_visit(fake_playwright, store, clock, visits):
    round(manager(store, clock, config("a")))

    profile = store.get("a")
    assert (profile.visits, profile.origins) == (1, [ORIGIN])


# --- health and recovery ---------------------------------------------------------


def test_a_health_page_that_does_not_load_makes_the_profile_unhealthy(
        fake_playwright, store, clock, visits):
    m = manager(store, clock, config("a"))
    m.reconcile()
    leftover = store.root / "a" / "leftover"
    leftover.write_text("x", encoding="utf-8")
    visits.append(NavigationError("net::ERR_CONNECTION_REFUSED"))

    [result] = round(m)

    assert result["health"] == "unhealthy"
    assert result["action"] == "rebuilt (no snapshot to restore)"      # the check after it passed
    assert "the health page did not load" in result["error"]
    assert not leftover.exists()                                       # rebuilt from nothing
    profile = store.get("a")
    assert profile.status == ACTIVE
    assert (profile.maintenances, profile.failures) == (0, 1)
    assert store.metrics()["profiles"]["a"]["rebuilt"] == 1


def test_an_unhealthy_profile_is_restored_from_its_newest_snapshot(fake_playwright, store,
                                                                   clock, visits):
    m = manager(store, clock, config("a"))
    round(m)
    newest = store.latest_snapshot("a")["path"]
    visits.append(NavigationError("boom"))
    clock.advance(3601)

    [result] = round(m)

    assert (result["health"], result["action"]) == ("unhealthy", "restored")
    assert store.get("a").restores == 1
    assert store.metrics()["profiles"]["a"]["restored"] == 1
    assert any(kind == "restore" and newest in detail for kind, detail in events(store, "a"))


def test_recovery_that_does_not_help_is_said_so(fake_playwright, store, clock, visits):
    m = manager(store, clock, config("a"))
    round(m)
    visits += [NavigationError("boom"), NavigationError("still down")]
    clock.advance(3601)

    [result] = round(m)

    assert result["action"] == "restored, still unhealthy: the health page did not load (still down)"
    assert store.get("a").status == ACTIVE              # not left marked as mid-maintenance


def test_a_browser_that_cannot_start_on_the_profile_is_recovered(fake_playwright, store, clock,
                                                                 visits):
    m = manager(store, clock, config("a"))
    round(m)
    # it does not start on either try (the check after the restore does)
    fake_playwright.playwright.chromium.launch_script = [RuntimeError("profile is broken")] * 2
    clock.advance(3601)

    [result] = round(m)

    assert (result["health"], result["action"]) == ("unhealthy", "restored")
    assert "profile is broken" in result["error"]


def test_a_start_that_fails_once_is_tried_again_before_any_recovery(
        fake_playwright, store, clock, visits):
    waits = []

    async def sleep(seconds):
        waits.append(seconds)

    m = manager(store, clock, config("a"), sleep=sleep)
    round(m)
    # Chromium quarantines a damaged file and starts again the next time
    fake_playwright.playwright.chromium.launch_script = [RuntimeError("one bad start")]
    clock.advance(3601)

    [result] = round(m)

    assert result["health"] == "ok"
    assert result["action"].startswith("opened on attempt 2; snapshot ")
    assert "one bad start" not in result["error"]
    assert store.get("a").restores == 0              # a healthy profile was not thrown away
    assert waits == [session_manager.OPEN_RETRY_S]


def test_open_attempts_decides_how_many_starts_count(fake_playwright, store, clock, visits):
    m = manager(store, clock, config("a", policy={"open_attempts": 1}))
    round(m)
    fake_playwright.playwright.chromium.launch_script = [RuntimeError("bad")]
    clock.advance(3601)

    [result] = round(m)

    assert (result["health"], result["action"]) == ("unhealthy", "restored")


def test_open_attempts_must_be_a_whole_number_of_at_least_one():
    assert policy_from({"open_attempts": 3})["open_attempts"] == 3
    with pytest.raises(ValueError, match="open_attempts must be a whole number, 1 or more"):
        policy_from({"open_attempts": 0})


def test_health_expectations_are_checked_against_what_the_page_reports(fake_playwright, store,
                                                                       clock, visits):
    m = manager(store, clock, config("a", health_expect={"token": "expired"}))

    [result] = round(m)

    assert result["health"] == "unhealthy"
    assert "'token': ['valid', 'expired']" in result["error"]


def test_on_unhealthy_retire_ends_the_session(fake_playwright, store, clock, visits):
    m = manager(store, clock, config("a", policy={"on_unhealthy": "retire"}))
    visits.append(NavigationError("down"))

    [result] = round(m)

    assert result["action"] == "retired" and result["generation"] == 2
    assert store.get("a").generation == 2 and store.get("a").status == ACTIVE
    assert store.metrics()["totals"]["retired"] == 1
    # the round that retired the old session is not also a failed maintenance
    # of the new one: its record starts clean, and it is due at once
    fresh = store.get("a")
    assert fresh.failures == 0 and fresh.last_maintenance_at is None

    assert [r["health"] for r in round(m)] == ["ok"]


def test_on_unhealthy_ignore_leaves_the_profile_alone(fake_playwright, store, clock, visits):
    m = manager(store, clock, config("a", policy={"on_unhealthy": "ignore"}))
    m.reconcile()
    (store.root / "a" / "still-here").write_text("x", encoding="utf-8")
    visits.append(NavigationError("down"))

    [result] = round(m)

    assert result["action"] == "left as it is (on unhealthy: ignore)"
    assert (store.root / "a" / "still-here").exists()


def test_a_profile_in_use_elsewhere_is_skipped_and_stays_due(fake_playwright, store, clock,
                                                             visits, monkeypatch):
    @asynccontextmanager
    async def busy(*args, **kwargs):
        raise ProfileInUseError("profile 'a' is in use by pid 4242 (workflow)")
        yield   # pragma: no cover - the claim is refused before anything opens

    monkeypatch.setattr(session_manager, "open_profile", busy)
    m = manager(store, clock, config("a"))

    [result] = round(m)

    assert result["health"] == "skipped" and "pid 4242" in result["error"]
    profile = store.get("a")
    assert profile.status == ACTIVE                       # not left as mid-maintenance
    assert profile.maintenances == 0 and profile.last_maintenance_at is None
    assert store.metrics()["profiles"]["a"]["skipped"] == 1


def test_a_bug_during_maintenance_does_not_strand_the_profile(fake_playwright, store, clock,
                                                              visits, monkeypatch):
    async def broken(session, spec):
        raise RuntimeError("bug")

    monkeypatch.setattr(session_manager, "check_health", broken)

    [result] = round(manager(store, clock, config("a")))

    assert result["health"] == "error" and "RuntimeError: bug" in result["error"]
    assert store.get("a").status == ACTIVE
    assert store.metrics()["profiles"]["a"]["errors"] == 1


def test_check_without_a_health_page_is_that_the_browser_started():
    assert asyncio.run(check_health(None, ProfileSpec(name="a"))) == {
        "ok": True, "reason": "the browser started on the profile"}


def test_check_with_expectations_needs_a_page_that_reports(monkeypatch):
    async def no_report(session, url, **kwargs):
        return {"report": None, "origin": ORIGIN}

    monkeypatch.setattr(session_manager, "visit", no_report)

    health = asyncio.run(check_health(None, ProfileSpec(name="a", health_url=HEALTH,
                                                        health_expect={"token": "valid"})))

    assert health == {"ok": False, "reason": "the health page offers no sessionReport() to check"}


# --- retirement ------------------------------------------------------------------


def test_retirement_ends_the_session_and_a_fresh_one_takes_its_place(fake_playwright, store,
                                                                     clock, visits):
    m = manager(store, clock, config("a", policy={"expires_after_s": 7200.0}))
    round(m)
    first_started = store.get("a").created_at
    (store.root / "a" / "from-the-old-session").write_text("x", encoding="utf-8")
    clock.advance(7201)

    results = round(m)

    assert [r["health"] for r in results] == ["retired", "ok"]     # retired, then the new one kept
    profile = store.get("a")
    assert (profile.generation, profile.status) == (2, ACTIVE)
    assert profile.created_at >= first_started
    assert not (store.root / "a" / "from-the-old-session").exists()
    # the old session's last state was saved before its directory was emptied
    assert [snap["kind"] for snap in store.snapshots("a")] == ["auto", "retirement", "auto"]
    assert ("retire", "generation 1") in events(store, "a")
    assert ("replace", "generation 2") in events(store, "a")
    assert store.metrics()["totals"]["retired"] == 1


def test_retirement_without_replacement_leaves_a_retired_record(fake_playwright, store, clock,
                                                                visits):
    m = manager(store, clock, config("a", policy={"expires_after_s": 7200.0,
                                                  "replace_on_retire": False}))
    round(m)
    last_good = store.get("a").last_maintenance_at
    clock.advance(7201)

    assert [r["health"] for r in round(m)] == ["retired"]
    profile = store.get("a")
    assert (profile.status, profile.generation) == (RETIRED, 1)
    assert profile.retired_at is not None
    # the retirement is in the ledger once (retire wrote it): the round that
    # found it did not also count as a failed maintenance
    assert profile.failures == 0 and profile.maintenances == 1
    assert profile.last_maintenance_at == last_good
    clock.advance(7201)
    assert round(m) == []                                   # nothing left to maintain


def test_the_store_stamps_with_the_managers_clock(fake_playwright, store, clock):
    """The store's "now" is the manager's clock: a round run under a moved
    clock is stamped with that time, in the profile and in the ledger."""
    m = manager(store, clock, config("a"))
    round(m)
    clock.advance(3 * 86400)

    round(m)

    profile = store.get("a")
    assert profile.last_maintenance_at == pytest.approx(clock.now())
    assert profile.last_maintenance_at > time.time() + 2 * 86400       # not the wall clock's
    [newest] = [run for run in store.runs("a") if run["started_at"] > time.time() + 86400]
    assert newest["started_at"] == pytest.approx(clock.now(), abs=5)
    assert len(store.runs("a")) == 2                                  # and only two runs on record


# --- restarts, parallelism, the loop ---------------------------------------------


def test_a_maintenance_a_crash_left_in_the_middle_is_checked_first(fake_playwright, store,
                                                                   clock, visits):
    round(manager(store, clock, config("a", "b")))
    store.set_status("a", MAINTAINING)             # the process died right here
    clock.advance(1)                                # nothing is due by the schedule

    results = round(manager(store, clock, config("a", "b")))

    assert [r["profile"] for r in results] == ["a"]
    assert store.get("a").status == ACTIVE
    assert ("interrupted", "found mid-maintenance at start; checking it first") in events(store, "a")


def test_profiles_are_maintained_in_parallel_up_to_the_limit(fake_playwright, store, clock,
                                                             visits, monkeypatch):
    real = session_manager.open_profile
    live = {"now": 0, "most": 0}

    @asynccontextmanager
    async def counted(*args, **kwargs):
        live["now"] += 1
        live["most"] = max(live["most"], live["now"])
        try:
            await asyncio.sleep(0.02)
            async with real(*args, **kwargs) as value:
                yield value
        finally:
            live["now"] -= 1

    monkeypatch.setattr(session_manager, "open_profile", counted)

    results = round(manager(store, clock, config("a", "b", "c", "d"), concurrency=2))

    assert len(results) == 4 and all(r["health"] == "ok" for r in results)
    assert live["most"] == 2                       # never more browsers at once than configured


def test_the_loop_rounds_on_the_interval_until_stopped(fake_playwright, store, clock, visits):
    sleeps = []

    async def sleep(seconds):
        sleeps.append(seconds)
        clock.advance(seconds)
        if len(sleeps) == 3:
            m.stop()

    m = manager(store, clock, config("a", policy={"maintain_every_s": 10.0}, poll=30.0),
                sleep=sleep)

    asyncio.run(m.run_forever())

    assert sleeps == [30.0, 30.0, 30.0]
    assert [run["trigger"] for run in store.runs("a")] == ["startup", "schedule", "schedule"]
    assert claim_is_free(store.manager_lock_path)   # the manager's own claim is released


def test_one_manager_per_profile_root(fake_playwright, store, clock):
    holder = FileLock(store.manager_lock_path)
    holder.acquire(purpose="another manager")

    async def between_rounds(seconds):
        # reached only if the lock was not taken: fail here, not by polling for ever
        raise AssertionError("a second manager started on a root that is already managed")

    try:
        with pytest.raises(ProfileInUseError, match="session manager"):
            asyncio.run(manager(store, clock, config("a"), sleep=between_rounds).run_forever())
    finally:
        holder.release()


# --- the record: metrics and structured events -----------------------------------


def test_metrics_add_up_across_generations(fake_playwright, store, clock, visits):
    m = manager(store, clock, config("a", policy={"expires_after_s": 7200.0}))
    round(m)
    clock.advance(3601)
    round(m)
    clock.advance(3601)
    round(m)                                       # past the lifetime: retired, then maintained

    metrics = store.metrics()
    assert metrics["totals"]["ok"] == 3 and metrics["totals"]["retired"] == 1
    assert metrics["totals"]["runs"] == 4
    one = metrics["profiles"]["a"]
    assert one["generation"] == 2
    assert (one["ok"], one["retired"], one["runs"]) == (3, 1, 4)    # across both generations
    assert one["duration_ms"]["max"] is not None


def test_every_event_is_also_a_structured_line(fake_playwright, store, clock, visits):
    round(manager(store, clock, config("a")))

    lines = [json.loads(line) for line in (store.root / "events.jsonl").read_text(
        encoding="utf-8").splitlines()]
    kinds = [line["event"] for line in lines]
    assert {"create", "open", "snapshot", "maintain"} <= set(kinds)
    maintain = next(line for line in lines if line["event"] == "maintain")
    assert maintain["profile"] == "a" and "ok" in maintain["detail"]
    assert "pid" in maintain and "at" in maintain


# --- the configuration -----------------------------------------------------------


def test_the_configuration_file_is_read(tmp_path):
    path = tmp_path / "sessions.toml"
    path.write_text('''
poll_interval_s = 5
concurrency = 3

[defaults]
maintain_every = "30m"
expires_after = "never"

[[profiles]]
name = "one"

[profiles.launch]
locale = "en-US"
proxy = "http://user:pass@proxy.example:8080"

[profiles.health]
url = "https://example.com/account"

[profiles.health.expect]
token = "valid"

[[profiles]]
name = "two"

[profiles.policy]
maintain_every = "2h"
''', encoding="utf-8")

    config = load_config(path)

    assert (config.poll_interval_s, config.concurrency) == (5.0, 3)
    one, two = config.profiles
    assert one.policy["maintain_every_s"] == 1800 and one.policy["expires_after_s"] == 0
    assert one.policy["renew_after_s"] == DEFAULT_POLICY["renew_after_s"]    # not overridden
    assert one.launch["proxy"] == {"server": "http://proxy.example:8080",
                                   "username": "user", "password": "pass"}
    assert one.health_url == "https://example.com/account"
    assert one.health_expect == {"token": "valid"}
    assert two.policy["maintain_every_s"] == 7200      # its own
    assert two.policy["expires_after_s"] == 0          # the default's
    assert two.launch == {} and two.health_url == ""


@pytest.mark.parametrize("text, message", [
    ("poll_interval_s = 0\n", "poll_interval_s"),
    ("concurrency = 0\n", "concurrency"),
    ('[defaults]\nmaintain_every = "sometime"\n', "not a duration"),
    ('[defaults]\non_unhealthy = "pray"\n', "on_unhealthy"),
    ("[defaults]\nkeep_snapshots = -1\n", "keep_snapshots"),
    ("[defaults]\nsomething_else = 1\n", "Unknown policy setting"),
    ("unknown_top = 1\n", "Unknown setting"),
    ('[[profiles]]\nname = "bad name"\n', "not usable"),
    ('[[profiles]]\nname = "a"\n[[profiles]]\nname = "a"\n', "listed twice"),
    ('[[profiles]]\nname = "a"\n[profiles.health]\nurl = "not a url"\n', "health.url"),
    ('[[profiles]]\nname = "a"\n[profiles.launch]\nproxy = "proxy"\n', "Cannot parse proxy"),
])
def test_configuration_mistakes_are_named(tmp_path, text, message):
    path = tmp_path / "sessions.toml"
    path.write_text(text, encoding="utf-8")

    with pytest.raises(ValueError, match=re.escape(message)):
        load_config(path)


def test_a_missing_configuration_file_is_named(tmp_path):
    with pytest.raises(ValueError, match="Cannot read the session configuration"):
        load_config(tmp_path / "nowhere.toml")


def test_the_starter_configuration_is_valid_and_never_overwrites(tmp_path):
    path = tmp_path / "sessions.toml"

    write_starter_config(path)

    config = load_config(path)
    assert [spec.name for spec in config.profiles] == ["main"]
    assert config.profiles[0].policy == DEFAULT_POLICY
    with pytest.raises(ValueError, match="already exists"):
        write_starter_config(path)


def test_policy_from_takes_numbers_and_never_and_refuses_the_rest():
    assert policy_from({"maintain_every": 90, "renew_after": "never"}) == {
        "maintain_every_s": 90.0, "renew_after_s": 0.0}
    with pytest.raises(ValueError):
        policy_from({"maintain_every": True})
    with pytest.raises(ValueError):
        policy_from({"replace_on_retire": "yes"})
