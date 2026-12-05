"""Tests for persistent profiles and the session lifecycle (fakes - no browser).

The browser is a fake, so these check the tool's own behaviour: what is
recorded, what is passed to Playwright, what is written to state files,
and where simulated time is allowed. That state really survives a browser
restart is checked against a real browser in test_sessions_live.py.
"""

import asyncio
import json
import shutil
import time
from datetime import datetime, timedelta, timezone

import pytest

import browser.profiles as profiles_engine
from browser.clock import PageClock
from browser.exceptions import (
    BrowserLaunchError,
    ClockNotAuthorizedError,
    ProfileInUseError,
    UnknownProfileError,
)
from browser.profiles import (
    LIVE,
    ROOT_ENV,
    TEST,
    Profile,
    ProfileStore,
    aged_cookies,
    format_pairs,
    load_state,
    open_profile,
    origin_of,
    restore,
    snapshot,
    visit,
    visit_profile,
    wipe,
    write_state,
)
from fakes import FakePlaywrightHandle

LOCAL = "http://127.0.0.1:8000/"
ORIGIN = "http://127.0.0.1:8000"


@pytest.fixture
def fake_playwright(monkeypatch) -> FakePlaywrightHandle:
    handle = FakePlaywrightHandle()
    monkeypatch.setattr("browser.manager.async_playwright", lambda: handle)
    return handle


@pytest.fixture
def store(tmp_path) -> ProfileStore:
    with ProfileStore(tmp_path / "profiles") as store:
        yield store


def driver(fake_playwright):
    return fake_playwright.playwright.chromium


def last_context(fake_playwright):
    return driver(fake_playwright).persistent_contexts[-1]


async def open_once(store, name, **kwargs):
    async with open_profile(store, name, **kwargs):
        pass


# --- the record ------------------------------------------------------------------


def test_create_makes_a_directory_and_a_record(store):
    profile = store.create("tester")

    assert profile.path == str(store.root / "tester")
    assert (store.root / "tester").is_dir()
    assert profile.opens == 0 and profile.origins == []
    assert profile.renew_after_s == 7 * 86400
    assert [event["kind"] for event in store.events("tester")] == ["create"]


def test_create_keeps_the_launch_options(store):
    store.create("tester", launch_options={"locale": "en-US"})

    assert store.get("tester").launch_options == {"locale": "en-US"}


@pytest.mark.parametrize("name", ["", "-lead", "with space", "a/b", "x" * 65, "profiles.db"])
def test_unusable_names_are_rejected(store, name):
    with pytest.raises(ValueError):
        store.create(name)


def test_duplicate_name_is_rejected(store):
    store.create("tester")

    with pytest.raises(ValueError):
        store.create("tester")


def test_negative_renew_after_is_rejected(store):
    with pytest.raises(ValueError):
        store.create("tester", renew_after_s=-1)


def test_unknown_profile_is_an_error(store):
    with pytest.raises(UnknownProfileError):
        store.get("ghost")


def test_root_is_profiles_unless_the_environment_says_otherwise(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv(ROOT_ENV, raising=False)
    with ProfileStore() as store:
        assert store.root == tmp_path / "profiles"

    monkeypatch.setenv(ROOT_ENV, str(tmp_path / "elsewhere"))
    with ProfileStore() as store:
        assert store.root == tmp_path / "elsewhere"


def test_delete_removes_record_directory_and_history(store):
    store.create("tester")
    store.event("tester", "open", "visit")
    (store.root / "tester" / "cookies").write_text("x", encoding="utf-8")

    store.delete("tester")

    assert not (store.root / "tester").exists()
    assert store.list() == []
    with pytest.raises(UnknownProfileError):
        store.get("tester")
    assert store.events("tester") == []


def test_age_and_the_renewal_policy():
    now = time.time()
    fresh = Profile("a", "p", created_at=now - 3600, renew_after_s=7 * 86400)
    assert fresh.age(now) == timedelta(hours=1)
    assert fresh.due_for_renewal(now) is False

    old = Profile("a", "p", created_at=now - 8 * 86400, renew_after_s=7 * 86400)
    assert old.due_for_renewal(now) is True

    never = Profile("a", "p", created_at=now - 400 * 86400, renew_after_s=0)
    assert never.due_for_renewal(now) is False


def test_record_open_and_visits(store):
    store.create("t")
    store.record_open(store.get("t"), reason="workflow")
    store.record_visits(store.get("t"), 2, origins=[ORIGIN])
    store.record_visits(store.get("t"), 1, origins=[ORIGIN, "https://b.example"])

    profile = store.get("t")
    assert (profile.opens, profile.visits) == (1, 3)
    assert profile.last_opened_at is not None
    assert profile.origins == [ORIGIN, "https://b.example"]       # each origin once
    assert [(e["kind"], e["detail"]) for e in store.events("t")] == [
        ("create", ""), ("open", "workflow")]


# --- opening ---------------------------------------------------------------------


def test_open_launches_the_profile_with_its_options_and_closes_it(fake_playwright, store):
    store.create("t", launch_options={"locale": "en-US",
                                      "viewport": {"width": 1280, "height": 720}})

    async def scenario():
        async with open_profile(store, "t", headless=True) as (profile, session):
            context = last_context(fake_playwright)
            inside = (profile.opens, len(session.pages),
                      session.pages[0] is context.pages[0])
            return session, inside

    session, inside = asyncio.run(scenario())
    viewport = {"width": 1280, "height": 720}
    assert driver(fake_playwright).persistent_calls == [
        (str(store.root / "t"),
         {"headless": True, "timeout": 30000, "locale": "en-US", "viewport": viewport})
    ]
    assert inside == (1, 1, True)       # the open is recorded; one page, the context's own
    assert session.is_closed            # leaving the block closed the browser
    assert driver(fake_playwright).launch_kwargs == []   # no shared browser just for this


def test_unknown_profile_fails_before_any_launch(fake_playwright, store):
    with pytest.raises(UnknownProfileError):
        asyncio.run(open_once(store, "ghost"))

    assert driver(fake_playwright).persistent_calls == []


def test_open_installs_the_clock_on_the_first_page(fake_playwright, store):
    store.create("t", kind=TEST)
    clock = PageClock(start=datetime(2026, 1, 31, 12, tzinfo=timezone.utc))

    asyncio.run(open_once(store, "t", clock=clock))

    assert last_context(fake_playwright).pages[0].clock.installs == [clock.start]


def test_launch_failure_names_the_profile_and_keeps_the_cause(fake_playwright, store):
    store.create("t")
    driver(fake_playwright).launch_error = RuntimeError("user data directory is in use")

    with pytest.raises(BrowserLaunchError) as excinfo:
        asyncio.run(open_once(store, "t"))

    assert str(store.root / "t") in str(excinfo.value)
    assert isinstance(excinfo.value.__cause__, RuntimeError)


# --- visiting --------------------------------------------------------------------


def test_visit_reuses_the_first_page_and_reports_what_it_says(fake_playwright, store):
    store.create("t")

    async def scenario():
        async with open_profile(store, "t") as (_, session):
            session.pages[0].title_text = "Test site"
            session.pages[0].evaluate_return = {"returning": True}
            return await visit(session, LOCAL)

    result = asyncio.run(scenario())
    page = last_context(fake_playwright).pages[0]
    assert page.goto_calls == [(LOCAL, "domcontentloaded")]
    assert len(page.context.pages) == 1                 # no second tab
    assert result == {"url": LOCAL, "title": "Test site", "report": {"returning": True},
                      "origin": ORIGIN, "errors": [], "cookies": []}
    assert page.listeners("pageerror") == []            # the listener is removed again


def test_visit_collects_errors_the_page_threw(fake_playwright, store):
    store.create("t")

    async def scenario():
        async with open_profile(store, "t") as (_, session):
            page = session.pages[0]
            real_goto = page.goto

            async def goto_then_throw(url, **kwargs):
                await real_goto(url, **kwargs)
                page.emit("pageerror", Exception("TOKEN_DAYS is not defined"))

            page.goto = goto_then_throw
            return await visit(session, LOCAL)

    result = asyncio.run(scenario())

    assert result["errors"] == ["TOKEN_DAYS is not defined"]


def test_visit_profile_records_the_visit_and_its_origin(fake_playwright, store):
    store.create("t")

    result = asyncio.run(visit_profile(store, "t", LOCAL))

    profile = store.get("t")
    assert (profile.opens, profile.visits, profile.origins) == (1, 1, [ORIGIN])
    assert result["clock"] is None                      # real time: nothing was simulated


def test_visit_profile_refuses_simulated_time_for_other_sites(fake_playwright, store):
    store.create("t")

    with pytest.raises(ClockNotAuthorizedError):
        asyncio.run(visit_profile(store, "t", "https://example.com/", age=timedelta(days=1)))

    assert driver(fake_playwright).persistent_calls == []   # nothing was launched


def test_visit_profile_ages_the_page_clock_for_a_local_site(fake_playwright, store):
    store.create("t", kind=TEST)

    result = asyncio.run(visit_profile(store, "t", LOCAL, age=timedelta(days=30)))

    assert last_context(fake_playwright).pages[0].clock.installs == [result["clock"].start]
    assert result["clock"].start == datetime.fromtimestamp(
        store.get("t").created_at, timezone.utc) + timedelta(days=30)


# --- snapshots and restores ------------------------------------------------------


def test_snapshot_shows_the_visited_origins_locally_and_writes_a_state_file(
        fake_playwright, store, tmp_path):
    store.create("t")
    store.set_origins("t", [ORIGIN])
    out = tmp_path / "state.json"

    result = asyncio.run(snapshot(store, "t", out))

    page = last_context(fake_playwright).pages[0]
    # the origin was shown a page served by the tool; nothing was requested
    assert page.goto_calls == [(ORIGIN + "/", "domcontentloaded")]
    assert page.routes == []                            # interception removed again
    assert result == {"path": str(out), "cookies": 1, "origins": 0, "kind": "manual",
                      "pruned": []}
    assert store.latest_snapshot("t")["path"] == str(out)     # registered for a restore
    state, note = load_state(out)
    assert state["cookies"][0]["name"] == "fake"
    assert note["profile"] == "t"
    assert note["session_started_at"] == store.get("t").created_at
    assert abs(note["captured_at"] - time.time()) < 5
    assert ("snapshot", f"manual {out}") in [(e["kind"], e["detail"]) for e in store.events("t")]


def test_restore_replaces_the_profile_with_a_state_file(fake_playwright, store, tmp_path):
    store.create("t")
    leftover = store.root / "t" / "old-cookie-store"
    leftover.write_text("stale", encoding="utf-8")
    started = time.time() - 20 * 86400
    soon = time.time() + 5 * 86400
    state = {
        "cookies": [
            {"name": "sid", "value": "abc", "domain": "127.0.0.1", "path": "/",
             "expires": soon + 35 * 86400},
            {"name": "short", "value": "x", "domain": "127.0.0.1", "path": "/", "expires": soon},
            {"name": "session", "value": "y", "domain": "127.0.0.1", "path": "/", "expires": -1},
        ],
        "origins": [{"origin": ORIGIN, "localStorage": [{"name": "first_seen", "value": "1"}]}],
    }
    path = tmp_path / "state.json"
    write_state(path, state, {"captured_at": time.time(), "session_started_at": started,
                              "profile": "other"})

    result = asyncio.run(restore(store, "t", path, age=timedelta(days=30)))

    assert result == {"cookies": 2, "expired": 1, "origins": 1, "age": timedelta(days=30)}
    assert not leftover.exists()                        # the old state is gone
    context = last_context(fake_playwright)
    added = context.add_cookies_calls
    assert [cookie["name"] for cookie in added] == ["sid", "session"]   # "short" lapsed
    assert added[0]["expires"] == pytest.approx(time.time() + 10 * 86400, abs=5)
    assert added[1] == {"name": "session", "value": "y", "domain": "127.0.0.1",
                        "path": "/", "expires": -1}
    page = context.pages[0]
    assert page.goto_calls == [(ORIGIN + "/", "domcontentloaded")]
    assert page.evaluate_calls[0][1] == {"first_seen": "1"}
    assert page.routes == []
    profile = store.get("t")
    # the session began when the captured one did, so a later age counts from there
    assert profile.created_at == pytest.approx(started)
    assert profile.origins == [ORIGIN]
    assert any(e["kind"] == "restore" and "30d" in e["detail"] for e in store.events("t"))


def test_restore_of_a_state_without_a_note_starts_the_session_now(fake_playwright, store,
                                                                   tmp_path):
    store.create("t")
    path = tmp_path / "plain.json"
    path.write_text(json.dumps({"cookies": [], "origins": []}), encoding="utf-8")
    before = time.time()

    asyncio.run(restore(store, "t", path))

    assert before <= store.get("t").created_at <= time.time()


def test_a_file_that_is_not_a_state_never_touches_the_profile(fake_playwright, store, tmp_path):
    store.create("t")
    keep = store.root / "t" / "cookies"
    keep.write_text("still here", encoding="utf-8")
    (tmp_path / "bad.json").write_text("{}", encoding="utf-8")

    for bad in (tmp_path / "bad.json", tmp_path / "missing.json"):
        with pytest.raises(ValueError):
            asyncio.run(restore(store, "t", bad))

    assert keep.read_text(encoding="utf-8") == "still here"
    assert driver(fake_playwright).persistent_calls == []


# --- pieces ----------------------------------------------------------------------


def test_aged_cookies_moves_expiries_and_leaves_out_the_lapsed_ones():
    now = time.time()
    cookies = [{"name": "long", "expires": now + 40 * 86400},
               {"name": "short", "expires": now + 5 * 86400},
               {"name": "session", "expires": -1},
               {"name": "none"}]

    kept, expired = aged_cookies(cookies, timedelta(days=30))

    assert [cookie["name"] for cookie in kept] == ["long", "session", "none"]
    assert kept[0]["expires"] == pytest.approx(now + 10 * 86400)
    assert kept[1] == {"name": "session", "expires": -1}
    assert expired == 1
    assert cookies[0]["expires"] == now + 40 * 86400      # the input is left as it was


def test_aged_cookies_without_an_age_changes_nothing():
    cookies = [{"name": "a", "expires": time.time() + 100}]

    assert aged_cookies(cookies, timedelta(0)) == (cookies, 0)


def test_wipe_empties_the_directory_but_keeps_it(store):
    profile = store.create("t")
    (store.root / "t" / "a").mkdir()
    (store.root / "t" / "a" / "b").write_text("x", encoding="utf-8")
    (store.root / "t" / "c").write_text("y", encoding="utf-8")

    asyncio.run(wipe(profile))

    assert (store.root / "t").is_dir()
    assert list((store.root / "t").iterdir()) == []


def test_wipe_replaces_a_file_that_took_the_profiles_place(store):
    profile = store.create("t")
    shutil.rmtree(store.root / "t")
    (store.root / "t").write_text("not a folder", encoding="utf-8")

    asyncio.run(wipe(profile))

    assert (store.root / "t").is_dir()
    assert list((store.root / "t").iterdir()) == []


def test_wipe_gives_up_clearly_on_a_locked_directory(store, monkeypatch):
    import pathlib

    profile = store.create("t")
    (store.root / "t" / "locked").write_text("x", encoding="utf-8")
    monkeypatch.setattr(profiles_engine, "WIPE_ATTEMPTS", 3)
    monkeypatch.setattr(profiles_engine, "WIPE_RETRY_S", 0)

    def locked(self):
        raise PermissionError("locked")

    monkeypatch.setattr(pathlib.Path, "unlink", locked)

    with pytest.raises(ProfileInUseError) as excinfo:
        asyncio.run(wipe(profile))
    assert "Close the browser" in str(excinfo.value)


def test_origin_of_keeps_scheme_and_port():
    assert origin_of("https://example.com:8443/a/b?x=1") == "https://example.com:8443"


def test_format_pairs_puts_a_report_on_one_line():
    assert format_pairs({"a": 1, "b": "x"}) == 'a=1 b="x"'


# --- claims, kinds, generations: what the previous release did not have -----------


def claim_is_free(lock_path) -> bool:
    from browser.locks import FileLock

    lock = FileLock(lock_path)
    lock.acquire()
    lock.release()
    return True


def test_a_live_profile_never_gets_a_simulated_clock(fake_playwright, store):
    from browser.clock import PageClock
    from browser.exceptions import ClockNotAuthorizedError

    store.create("t")                                   # a live profile
    clock = PageClock(start=datetime(2026, 1, 31, 12, tzinfo=timezone.utc))

    with pytest.raises(ClockNotAuthorizedError) as excinfo:
        asyncio.run(open_once(store, "t", clock=clock))

    assert "limited to test profiles" in str(excinfo.value)
    assert driver(fake_playwright).persistent_calls == []          # nothing was launched
    assert claim_is_free(store.lock_path("t"))


def test_a_profile_is_claimed_while_its_browser_is_open(fake_playwright, store):
    import os

    from browser.locks import FileLock

    store.create("t")
    lock = FileLock(store.lock_path("t"), label="profile 't'")

    async def scenario():
        async with open_profile(store, "t", reason="visit"):
            holder = lock.holder()
            assert (holder["purpose"], holder["pid"]) == ("visit", os.getpid())
            with pytest.raises(ProfileInUseError):            # a second handle, same process
                lock.acquire()
            assert (store.root / "t.lock").exists()

    asyncio.run(scenario())

    assert claim_is_free(store.lock_path("t"))                  # released with the browser


def test_another_task_cannot_open_the_same_profile(fake_playwright, store):
    store.create("t")

    async def second():
        with pytest.raises(ProfileInUseError) as excinfo:
            async with open_profile(store, "t"):
                pass
        return str(excinfo.value)

    async def scenario():
        async with open_profile(store, "t", reason="workflow"):
            return await asyncio.create_task(second())

    message = asyncio.run(scenario())

    assert "is in use by pid" in message and "(workflow)" in message


def test_opening_the_same_profile_twice_in_one_task_is_refused(fake_playwright, store):
    store.create("t")

    async def scenario():
        async with open_profile(store, "t"):
            with pytest.raises(ProfileInUseError, match="already open in this process"):
                async with open_profile(store, "t"):
                    pass

    asyncio.run(scenario())

    assert claim_is_free(store.lock_path("t"))


def test_a_store_from_the_previous_release_is_brought_up_to_date(tmp_path):
    import sqlite3

    from browser.profiles import ACTIVE, LIVE

    root = tmp_path / "profiles"
    root.mkdir()
    old = sqlite3.connect(root / "profiles.db")
    old.executescript("""
        CREATE TABLE profiles (
            name TEXT PRIMARY KEY, path TEXT NOT NULL, created_at REAL NOT NULL, last_opened_at REAL,
            opens INTEGER NOT NULL DEFAULT 0, visits INTEGER NOT NULL DEFAULT 0,
            renew_after_s REAL NOT NULL, launch_options TEXT NOT NULL DEFAULT '{}',
            origins TEXT NOT NULL DEFAULT '[]');
        CREATE TABLE profile_events (id INTEGER PRIMARY KEY AUTOINCREMENT, profile TEXT NOT NULL,
            at REAL NOT NULL, kind TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '');
    """)
    old.execute("INSERT INTO profiles (name, path, created_at, renew_after_s) "
                "VALUES ('old', ?, 1000.0, 60.0)", (str(root / "old"),))
    old.execute("INSERT INTO profile_events (profile, at, kind, detail) "
                "VALUES ('old', 1001.0, 'open', 'visit')")
    old.commit()
    old.close()

    with ProfileStore(root) as store:
        profile = store.get("old")
        assert (profile.kind, profile.status, profile.generation, profile.policy) == (
            LIVE, ACTIVE, 1, {})
        assert profile.renew_after_s == 60.0 and profile.created_at == 1000.0   # kept as it was
        assert store.events("old") == [{"at": 1001.0, "kind": "open", "detail": "visit"}]
        assert store.metrics()["profiles"]["old"]["generation"] == 1
        assert store.runs() == [] and store.snapshots_all() == []
        store.create("new", kind=TEST)                 # new columns next to the old row
        assert [p.name for p in store.list()] == ["old", "new"]


def test_retire_continues_or_stops_by_the_rules(store):
    from browser.profiles import ACTIVE, RETIRED

    store.create("a")
    store.record_open(store.get("a"), reason="visit")
    before = store.get("a").created_at

    fresh = store.retire("a", replace=True)

    assert (fresh.generation, fresh.status, fresh.opens) == (2, ACTIVE, 0)
    assert fresh.created_at >= before and fresh.retired_at is None
    stopped = store.retire("a", replace=False)
    assert (stopped.status, stopped.generation) == (RETIRED, 2)
    assert stopped.retired_at is not None
    assert [e["kind"] for e in store.events("a")] == ["create", "open", "retire", "replace", "retire"]


def test_a_skipped_maintenance_is_logged_but_not_counted(store):
    from browser.profiles import ACTIVE, MAINTAINING

    store.create("a")
    store.set_status("a", MAINTAINING)
    skipped = store.record_maintenance(store.get("a"), duration_ms=12.5, trigger="schedule",
                                       health="skipped", error="in use")
    assert skipped.status == ACTIVE
    assert skipped.maintenances == 0 and skipped.last_maintenance_at is None

    store.set_status("a", MAINTAINING)
    failed = store.record_maintenance(store.get("a"), duration_ms=900.0, trigger="schedule",
                                      health="error", error="bug")
    assert (failed.status, failed.failures, failed.maintenances) == (ACTIVE, 1, 0)

    assert [(r["health"], r["duration_ms"], r["error"]) for r in store.runs("a")] == [
        ("skipped", 12.5, "in use"), ("error", 900.0, "bug")]
    metrics = store.metrics()["profiles"]["a"]
    assert (metrics["skipped"], metrics["errors"], metrics["runs"]) == (1, 1, 2)


def test_snapshots_are_found_by_generation_and_kind_and_pruned_by_rule(store, tmp_path):
    store.create("a")
    first = store.record_snapshot(store.get("a"), tmp_path / "1.json", captured_at=1.0,
                                  cookies=1, origins=0, kind="auto")
    second = store.record_snapshot(store.get("a"), tmp_path / "2.json", captured_at=2.0,
                                   cookies=1, origins=0, kind="auto")
    by_hand = store.record_snapshot(store.get("a"), tmp_path / "hand.json", captured_at=2.5,
                                    cookies=1, origins=0, kind="manual")
    store.record_snapshot(store.get("a"), tmp_path / "last.json", captured_at=2.8,
                          cookies=1, origins=0, kind="retirement")
    store.retire("a", replace=True)
    third = store.record_snapshot(store.get("a"), tmp_path / "3.json", captured_at=3.0,
                                  cookies=0, origins=0, kind="auto")

    assert store.latest_snapshot("a")["id"] == third["id"]
    assert store.latest_snapshot("a", kind="retirement")["path"] == str(tmp_path / "last.json")
    assert store.latest_snapshot("a", generation=1, kind="auto")["id"] == second["id"]
    assert store.prune_snapshots("a", keep=1, generation=1) == [str(tmp_path / "1.json")]
    # left: the newer automatic one, the one by hand, the retirement one, the new generation's
    assert [snap["path"] for snap in store.snapshots("a")] == [
        str(tmp_path / name) for name in ("2.json", "hand.json", "last.json", "3.json")]
    assert store.prune_snapshots("a", keep=0, generation=1) == []     # 0 keeps everything


def test_the_event_log_is_one_json_object_per_line(store):
    import json as json_module

    store.create("a")
    store.event("a", "custom", "a detail")

    lines = [json_module.loads(line) for line in
             (store.root / "events.jsonl").read_text(encoding="utf-8").splitlines()]

    assert [(line["event"], line["profile"], line["detail"]) for line in lines] == [
        ("create", "a", ""), ("custom", "a", "a detail")]
    assert all("at" in line and "pid" in line for line in lines)


def test_cookies_are_reported_by_name_and_lifetime_never_by_value(fake_playwright, store):
    import json as json_module

    from browser.profiles import cookies_for

    store.create("t")
    cookies = [{"name": "sid", "value": "secret", "expires": time.time() + 120},
               {"name": "tmp", "value": "x", "expires": -1}]

    async def scenario():
        async with open_profile(store, "t") as (_, session):
            session.context.cookie_jar = cookies         # the fake hands out copies
            return await cookies_for(session, LOCAL)

    summary = asyncio.run(scenario())

    assert summary == [{"name": "sid", "expires_in_s": pytest.approx(120, abs=1)},
                       {"name": "tmp", "expires_in_s": None}]
    assert "secret" not in json_module.dumps(summary)


def test_snapshot_file_names_never_overwrite(tmp_path):
    from browser.profiles import _fresh_path

    (tmp_path / "s").mkdir()
    first = _fresh_path(tmp_path / "s", "g1-100.json")
    first.write_text("{}", encoding="utf-8")

    assert _fresh_path(tmp_path / "s", "g1-100.json").name == "g1-100-2.json"


def test_proxy_urls_and_names():
    from browser.profiles import format_policy, proxy_option, valid_name

    assert proxy_option("http://user:p%40ss@proxy.example:8080") == {
        "server": "http://proxy.example:8080", "username": "user", "password": "p@ss"}
    assert proxy_option("proxy.example:3128") == {"server": "http://proxy.example:3128"}
    with pytest.raises(ValueError):
        proxy_option("proxy")
    assert valid_name("main-1") and not valid_name("profiles.db") and not valid_name("x x")
    assert format_policy({}) == "not managed (no session manager policy)"
    assert format_policy({"maintain_every_s": 21600, "expires_after_s": 0}) == (
        "maintain every 6h, expires after never, renew after never, snapshot every never, "
        "keep all, on unhealthy: restore, replace on retire: yes, open tries: 2")
