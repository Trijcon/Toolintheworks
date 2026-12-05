"""Tests for persistent profiles and the session lifecycle (fakes - no browser).

The browser is a fake, so these check the tool's own behaviour: what is
recorded, what is passed to Playwright, what is written to state files,
and where simulated time is allowed. That state really survives a browser
restart is checked against a real browser in test_sessions_live.py.
"""

import asyncio
import json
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
    ROOT_ENV,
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
    store.create("t")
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
                      "origin": ORIGIN, "errors": []}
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
    store.create("t")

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
    assert result == {"path": str(out), "cookies": 1, "origins": 0}
    state, note = load_state(out)
    assert state["cookies"][0]["name"] == "fake"
    assert note["profile"] == "t"
    assert note["session_started_at"] == store.get("t").created_at
    assert abs(note["captured_at"] - time.time()) < 5
    assert ("snapshot", str(out)) in [(e["kind"], e["detail"]) for e in store.events("t")]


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
