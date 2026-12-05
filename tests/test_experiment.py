"""Tests for the session-age experiment: what each measurement takes from
where, and how the experiment is kept to the isolated environment. The
real numbers, from a real browser, are in test_sessions_live.py."""

import asyncio
import time
from datetime import timedelta

import pytest

import browser.experiment as experiment
from browser.profiles import LIVE, Profile, ProfileStore
from browser.experiment import AGES_DAYS, _measure, format_experiment, run_age_experiment


def measurement(days=7, **overrides):
    restored = {"cookies": 1, "expired": 0, "origins": 1, "age": timedelta(days=days)}
    aged = {"report": {"age_days": float(days), "token": "valid", "returning": True, "visits": 2,
                       "page_now": "T+age",
                       "server": {"age_days": 0.0, "first_seen": "T"}},
            "cookies": [{"name": "sid", "expires_in_s": 2500000.0}]}
    clocked = {"report": {"age_days": float(days), "server": {"age_days": 0.0001}},
               "cookies": [{"name": "sid", "expires_in_s": 2500000.0}]}
    profile = Profile("aged-7d", "p", created_at=time.time() - 12.5)
    for key, value in overrides.items():
        {"restored": restored, "aged": aged, "clocked": clocked}[key].update(value)
    return _measure(days, restored, aged, clocked, profile, {"first_seen": "T"})


# --- one measurement: four clocks, each from its own source ----------------------


def test_each_clock_comes_from_its_own_source():
    row = measurement(7)

    assert row["requested_age_days"] == 7
    # browser-side simulated time: the page's clock, moved by the test
    assert row["browser_simulated"]["age_days"] == 7.0
    assert row["browser_simulated"]["token"] == "valid"
    # actual elapsed time: the tool's record of when the session began
    assert row["actual_elapsed_s"] == pytest.approx(12.5, abs=0.2)
    # cookie expiration by the browser's real clock, for both ways of ageing
    assert row["cookie_expiration"]["page_clock_only"] == {
        "present": ["sid"], "seconds_to_expiry": {"sid": 2500000.0}}
    assert row["cookie_expiration"]["aged_restore"] == {"kept": 1, "expired": 0}
    # server-side session age: the server's clock, never moved
    assert row["server_session"] == {"age_days": 0.0, "same_session_as_baseline": True,
                                     "page_clock_only_age_days": 0.0001}


def test_the_page_clock_follows_the_requested_age_and_nothing_else_does():
    for days in AGES_DAYS:
        row = measurement(days)
        assert row["browser_simulated"]["age_days"] == days
        assert row["actual_elapsed_s"] < 60                # seconds, whatever the age
        assert row["server_session"]["age_days"] == 0.0


def test_lapsed_cookies_and_a_new_server_session_are_recorded():
    row = measurement(90, restored={"cookies": 0, "expired": 1},
                      aged={"report": {"age_days": 90.0, "server": {
                          "age_days": 0.0, "first_seen": "LATER"}}})

    assert row["cookie_expiration"]["aged_restore"] == {"kept": 0, "expired": 1}
    assert row["server_session"]["same_session_as_baseline"] is False


def test_a_cookie_set_only_for_the_session_has_no_expiry():
    clocked = {"report": {}, "cookies": [{"name": "sid", "expires_in_s": None}]}
    row = measurement(1, clocked=clocked)

    assert row["cookie_expiration"]["page_clock_only"]["seconds_to_expiry"] == {"sid": None}


# --- the table -------------------------------------------------------------------


def test_the_table_shows_every_clock_in_its_column():
    rows = [measurement(1), measurement(365, restored={"cookies": 0, "expired": 1},
                                        aged={"report": {"age_days": 365.0,
                                                         "server": {"first_seen": "LATER"}}})]

    lines = format_experiment({"site": "http://127.0.0.1:8000/", "rows": rows}).splitlines()

    row_one = next(line for line in lines if line.strip().startswith("1d"))
    row_365 = next(line for line in lines if line.strip().startswith("365d"))
    assert "1.00 d" in row_one and "1 kept" in row_one and "same session" in row_one
    assert "365.00 d" in row_365 and "0 kept, 1 expired" in row_365 and "a new session" in row_365
    assert lines[0] == "Session-age experiment on http://127.0.0.1:8000/"
    assert "Isolated environment" in lines[1]
    legend = [line.strip() for line in lines]
    assert any(line.startswith("page clock") for line in legend)
    assert any(line.startswith("server session") for line in legend)


def test_a_page_that_reported_no_age_shows_a_question_mark_not_a_crash():
    lines = format_experiment({"site": "http://127.0.0.1:8000/", "rows": [
        measurement(1, aged={"report": {}})]}).splitlines()

    row = next(line for line in lines if line.strip().startswith("1d"))
    assert "?" in row and "a new session" in row     # no age, no known server session


# --- the experiment itself, with the browser steps stood in for ------------------


@pytest.fixture
def store(tmp_path) -> ProfileStore:
    with ProfileStore(tmp_path / "profiles") as store:
        yield store


def test_the_experiment_uses_test_profiles_only_and_ages_on_both_sides(store, monkeypatch):
    calls = []

    async def fake_visit(store_, name, url, *, age=None, headless=True):
        calls.append(("visit", name, age))
        return {"report": {"server": {"first_seen": "T"}}, "cookies": []}

    async def fake_snapshot(store_, name, path=None, **kwargs):
        calls.append(("snapshot", name))
        return {"path": "state.json"}

    async def fake_restore(store_, name, path, *, age=timedelta(0), **kwargs):
        calls.append(("restore", name, age))
        return {"cookies": 1, "expired": 0}

    monkeypatch.setattr(experiment, "visit_profile", fake_visit)
    monkeypatch.setattr(experiment, "snapshot", fake_snapshot)
    monkeypatch.setattr(experiment, "restore", fake_restore)

    results = asyncio.run(run_age_experiment(store, ages=(1, 30)))

    assert all(profile.kind == "test" for profile in store.list())
    assert sorted(profile.name for profile in store.list()) == [
        "aged-1d", "aged-30d", "experiment-baseline"]
    assert results["site"].startswith("http://127.0.0.1:")       # the bundled local site
    day = timedelta(days=1)
    assert calls == [
        ("visit", "experiment-baseline", None),
        ("snapshot", "experiment-baseline"),
        ("restore", "aged-1d", day), ("visit", "aged-1d", day),
        ("visit", "experiment-baseline", day),
        ("restore", "aged-30d", 30 * day), ("visit", "aged-30d", 30 * day),
        ("visit", "experiment-baseline", 30 * day),
    ]
    assert [row["requested_age_days"] for row in results["rows"]] == [1, 30]


def test_a_live_profile_never_takes_part(store):
    store.create("experiment-baseline")                    # a live profile with that name

    with pytest.raises(ValueError, match="already exists"):
        asyncio.run(run_age_experiment(store, ages=(1,)))


@pytest.mark.parametrize("ages", [(), (-1,), (1.5,), (True,)])
def test_ages_are_whole_days(store, ages):
    with pytest.raises(ValueError):
        asyncio.run(run_age_experiment(store, ages=ages))
    assert store.list() == []                              # refused before anything was made
