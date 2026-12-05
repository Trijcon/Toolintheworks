"""The session lifecycle, the session manager and the acceptance workflow
against a real browser, on the bundled local site.

Opt in with TOOLINTHEWORKS_LIVE=1. These start Chromium headless and talk
only to 127.0.0.1. They are the check that state really survives a browser
restart, that the manager's recovery works on real directories, and that
the acceptance workflow (through the project's own engine) completes for
persistent sessions and measurably fails for fresh ones.
"""

import asyncio
import json
import os
import shutil
import time
from datetime import timedelta
from pathlib import Path

import pytest

from browser.acceptance import HUMAN_GATE_REASON
from browser.exceptions import ClockNotAuthorizedError
from browser.profiles import (
    TEST,
    ProfileStore,
    load_state,
    restore,
    snapshot,
    visit_profile,
)
from browser.testsite import LocalTestSite, lifecycle_demo

pytestmark = pytest.mark.skipif(
    not os.environ.get("TOOLINTHEWORKS_LIVE"),
    reason="starts a real browser: set TOOLINTHEWORKS_LIVE=1 to run",
)


@pytest.fixture
def site():
    with LocalTestSite() as site:
        yield site


@pytest.fixture
def store(tmp_path):
    with ProfileStore(tmp_path / "profiles") as store:
        yield store


def test_the_session_survives_closing_the_browser(store, site):
    store.create("t")
    url = site.base_url + "/"

    first = asyncio.run(visit_profile(store, "t", url))
    again = asyncio.run(visit_profile(store, "t", url))

    assert first["report"]["returning"] is False and first["report"]["token"] == "issued"
    assert again["report"]["returning"] is True and again["report"]["token"] == "valid"
    assert again["report"]["visits"] == 2
    # the server recognised the cookie the first visit was given
    assert [visited["report"]["server"]["visits"] for visited in (first, again)] == [1, 2]
    assert site.session_count == 1
    assert store.get("t").opens == 2


def test_a_simulated_age_reaches_the_page_and_nothing_else(store, site):
    store.create("t", kind=TEST)                 # simulated time: test profiles only
    url = site.base_url + "/"
    asyncio.run(visit_profile(store, "t", url))
    started = store.get("t").created_at

    aged = asyncio.run(visit_profile(store, "t", url, age=timedelta(days=30)))

    page = aged["report"]
    assert abs(page["age_days"] - 30) < 0.01
    assert page["token"] == "expired"                  # its 30-day lifetime is over
    # the server's clock never moved: it counts a visit and sees no age
    assert page["server"]["visits"] == 2 and page["server"]["age_days"] < 0.01
    assert aged["clock"].start.timestamp() == pytest.approx(started + 30 * 86400)
    assert store.get("t").age() < timedelta(minutes=1)  # the tool's own record stays true


def test_simulated_time_is_refused_for_another_site_before_any_launch(store):
    store.create("t", kind=TEST)

    with pytest.raises(ClockNotAuthorizedError):
        asyncio.run(visit_profile(store, "t", "https://example.com/", age=timedelta(days=1)))

    assert store.get("t").opens == 0


def test_a_snapshot_restores_into_another_profile_and_reproduces_the_state(
        store, site, tmp_path):
    store.create("t", kind=TEST)                 # simulated time: test profiles only
    url = site.base_url + "/"
    asyncio.run(visit_profile(store, "t", url))
    path = tmp_path / "state.json"

    result = asyncio.run(snapshot(store, "t", path))

    assert result == {"path": str(path), "cookies": 1, "origins": 1,
                      "kind": "manual", "pruned": []}
    state, note = load_state(path)
    assert note["profile"] == "t"
    assert state["origins"][0]["origin"] == site.base_url

    def numbers(visited):
        page = visited["report"]
        return page["visits"], round(page["age_days"], 2), page["token"]

    store.create("copy", kind=TEST)
    asyncio.run(restore(store, "copy", path))
    first = asyncio.run(visit_profile(store, "copy", url, age=timedelta(days=30)))
    # back to the same state, then the same numbers again
    asyncio.run(restore(store, "copy", path))
    second = asyncio.run(visit_profile(store, "copy", url, age=timedelta(days=30)))

    assert numbers(first) == numbers(second) == (2, 30.0, "expired")
    # the restored profile continues the captured session as the server sees it
    assert first["report"]["server"]["visits"] == 2
    assert store.get("copy").created_at == pytest.approx(store.get("t").created_at)


def test_restoring_with_an_age_lapses_cookies_on_the_real_clock(store, site, tmp_path):
    store.create("t", kind=TEST)                 # simulated time: test profiles only
    url = site.base_url + "/"
    asyncio.run(visit_profile(store, "t", url))
    path = tmp_path / "state.json"
    asyncio.run(snapshot(store, "t", path))
    store.create("old", kind=TEST)

    restored = asyncio.run(restore(store, "old", path, age=timedelta(days=45)))
    visited = asyncio.run(visit_profile(store, "old", url, age=timedelta(days=45)))

    assert restored["expired"] == 1                    # the 30-day session cookie
    assert visited["report"]["age_days"] == pytest.approx(45, abs=0.01)
    assert visited["report"]["server"]["visits"] == 1  # a new server session
    assert site.session_count == 2


def test_restore_needs_nothing_from_the_site(store, tmp_path):
    """A state captured from an origin that is not running still restores."""
    gone = "http://127.0.0.1:9"
    state = {"cookies": [], "origins": [
        {"origin": gone, "localStorage": [{"name": "k", "value": "v"}]}]}
    path = tmp_path / "gone.json"
    path.write_text(json.dumps(state), encoding="utf-8")
    store.create("t")
    before = time.time()

    asyncio.run(restore(store, "t", path))

    assert time.time() - before < 20                 # nothing waited on a connection
    assert store.get("t").origins == [gone]


def test_the_demo_tells_the_same_story(store):
    lines = []
    results = asyncio.run(lifecycle_demo(store, say=lines.append))

    assert results["first"]["report"]["returning"] is False
    assert results["again"]["report"]["returning"] is True
    assert results["aged"]["report"]["age_days"] == 30
    assert results["aged"]["report"]["server"]["age_days"] < 0.01
    assert {key: results["snapshot"][key] for key in ("cookies", "origins", "kind")} == {
        "cookies": 1, "origins": 1, "kind": "manual"}
    assert results["restored"]["report"]["visits"] == 4
    assert results["restored"]["report"]["age_days"] == 30
    assert results["expired"]["report"]["age_days"] == 45
    assert results["expired"]["report"]["server"]["visits"] == 1
    assert sum(line.startswith("   page:") for line in lines) == 5


# -- the session manager on real browsers -----------------------------------------


def _manager_config(site_url, *names, concurrency=3):
    from browser.session_manager import DEFAULT_POLICY, ManagerConfig, ProfileSpec

    policy = {**DEFAULT_POLICY, "maintain_every_s": 3600.0, "keep_snapshots": 2}
    return ManagerConfig(poll_interval_s=30, concurrency=concurrency, profiles=tuple(
        ProfileSpec(name=name, policy=policy, health_url=site_url + "/") for name in names))


def test_the_manager_maintains_profiles_in_parallel(store, site):
    from browser.session_manager import SessionManager

    manager = SessionManager(store, _manager_config(site.base_url, "a", "b", "c"),
                             say=lambda line: None)
    started = time.monotonic()
    results = asyncio.run(manager.run_once(trigger="startup"))
    duration = time.monotonic() - started

    assert [(r["profile"], r["health"]) for r in results] == [
        ("a", "ok"), ("b", "ok"), ("c", "ok")]
    assert all(r["action"].startswith("snapshot g1-") for r in results)
    assert duration < 60                     # three real browsers, three server sessions
    assert site.session_count == 3
    for name in ("a", "b", "c"):
        assert len(store.snapshots(name)) == 1
        assert store.get(name).maintenances == 1
    # a second round: nothing is due
    assert asyncio.run(manager.run_once()) == []


def test_an_interrupted_maintenance_is_checked_first_on_restart(store, site):
    from browser.session_manager import SessionManager

    manager = SessionManager(store, _manager_config(site.base_url, "a", "b"),
                             say=lambda line: None)
    asyncio.run(manager.run_once(trigger="startup"))
    store.set_status("a", "maintaining")     # a crash left it here

    results = asyncio.run(manager.run_once(trigger="startup"))

    assert [r["profile"] for r in results] == ["a"]
    assert store.get("a").status == "active"


def test_the_manager_restores_a_profile_that_will_not_open(store, site):
    """A damaged file costs the browser one start (it quarantines the file
    and starts again), so the restore path needs a profile that no retry
    can open."""
    from browser.session_manager import SessionManager

    clock = [time.time()]
    manager = SessionManager(store, _manager_config(site.base_url, "victim"),
                             say=lambda line: None, now=lambda: clock[0])
    asyncio.run(manager.run_once(trigger="startup"))
    shutil.rmtree(store.root / "victim")         # its place is taken by a file
    (store.root / "victim").write_text("not a folder", encoding="utf-8")
    clock[0] += 3601.0                           # due again: no waiting for the interval

    results = asyncio.run(manager.run_once(trigger="acceptance"))

    assert [(r["profile"], r["health"]) for r in results] == [("victim", "unhealthy")]
    assert results[0]["action"] == "restored"
    assert store.get("victim").status == "active"
    # and the restored profile really works again: it continues the server
    # session it had before (startup visit, the manager's check, this one)
    visited = asyncio.run(visit_profile(store, "victim", site.base_url + "/"))
    assert visited["report"]["server"]["visits"] == 3
    assert site.session_count == 1


# -- the acceptance workflow, through the engine -----------------------------------


def _run_store(tmp_path):
    from app.database import connect
    from app.runs import WorkflowRunStore

    db_path = str(tmp_path / "runs.db")
    return WorkflowRunStore(connect(db_path)), db_path


def _runs_of(results, label):
    return [run for run in results["runs"] if run["scenario"] == label]


def test_the_acceptance_workflow_across_session_kinds(tmp_path):
    """The numbers the evaluation rests on: one real run of every scenario."""
    from browser.acceptance import crash_in_subprocess, format_suite, run_acceptance_suite

    async def scenario():
        with ProfileStore(tmp_path / "profiles") as store:
            run_store, db_path = _run_store(tmp_path)
            return await run_acceptance_suite(
                store, run_store=run_store, db_path=db_path, login_min_age_s=1.5,
                crash_command=crash_in_subprocess, say=lambda line: None)

    results = asyncio.run(scenario())
    print("\n" + format_suite(results))
    out = os.environ.get("TOOLINTHEWORKS_ACCEPTANCE_OUT")
    if out:
        Path(out).write_text(json.dumps(results, indent=2), encoding="utf-8")
    by = {s["scenario"]: s for s in results["scenarios"]}

    # fresh sessions: the account flow works, the restart check cannot
    fresh = by["fresh session"]
    assert fresh["runs"] == 2 and fresh["completed"] == 0 and fresh["outcome"] == "failed"
    first, again = _runs_of(results, "fresh session")
    assert [step["status"] for step in first["steps"].values()] == ["success"] * 5 + ["failed"]
    assert "did not survive" in first["steps"]["persist_session"]["error"]
    assert first["launches"] == 2 and first["trace"]["restart_survived"] is False
    assert first["trace"]["account_existed"] is False
    assert again["trace"]["account_existed"] is True      # the second browser found it

    # a persistent profile: the whole flow once, then almost nothing to do
    keeper = by["persistent profile"]
    assert keeper["outcome"] == "completed" and keeper["runs"] == 2
    first_run, second_run = _runs_of(results, "persistent profile")
    assert first_run["trace"]["login_form_used"] is True
    assert first_run["trace"]["restart_survived"] is True and first_run["launches"] == 2
    assert second_run["trace"]["signed_in_at_start"] is True
    assert "login_form_used" not in second_run["trace"]
    assert second_run["steps"]["login"]["attempts"] == 1
    assert second_run["duration_s"] < first_run["duration_s"]

    # the same signed-in state restored N days older: 1d still signed in,
    # 30d and beyond logged out by cookie expiry and let back in
    for days in results["ages"]:
        assert by[f"restored, {days}d older"]["outcome"] == "completed"
    aged1 = _runs_of(results, "restored, 1d older")[0]
    assert aged1["restored"]["expired"] == 0 and aged1["trace"]["signed_in_at_start"] is True
    for days in (30, 90, 365):
        aged = _runs_of(results, f"restored, {days}d older")[0]
        assert aged["restored"]["expired"] == aged1["restored"]["cookies"] > 0
        assert aged["trace"]["signed_in_at_start"] is False
        assert aged["trace"]["login_form_used"] is True
        assert aged["steps"]["login"]["attempts"] > aged1["steps"]["login"]["attempts"]

    # the environment is the profile's: the page saw the configured agent
    env = by["persistent profile, configured environment"]
    assert env["outcome"] == "completed" and env["runs"] == 2
    seen = _runs_of(results, "persistent profile, configured environment")[
        0]["trace"]["environment"]
    assert seen == {"user_agent": "ToolintheworksAcceptance/1.0 (local test site only)",
                    "language": "de-DE"}

    # a hard kill mid-run: without a checkpoint the resume could not get
    # back in (the resumed browser's requests carried no cookies; the run
    # failed transiently and would keep being retried until exhausted) -
    # measured 3 of 3, and the reason the checkpoint exists
    crash = by["crash mid-run, then resume"]
    assert crash["outcome"] == "failed"
    assert crash["phases"] == ["the crash", "resume"]
    killed, resumed = _runs_of(results, "crash mid-run, then resume")
    assert killed["status"] == "interrupted" and not killed["completed"]
    assert [step["status"] for step in killed["steps"].values()] == [
        "success", "success", "success", "running"]      # login never got a verdict
    assert resumed["steps"]["login"]["status"] == "failed"
    assert isinstance(killed["cookies_on_disk"], list)   # observed, not relied on

    # with the checkpoint the same kill is fully recovered: the login's
    # success was recorded only after its state was saved, so the record
    # and the browser agree - the resumed browser is signed in again (the
    # same server session), and only what came after the checkpoint re-runs
    kept = by["crash after a checkpoint, then resume"]
    killed_kept, resumed_kept = _runs_of(results, "crash after a checkpoint, then resume")
    assert kept["outcome"] == "completed" and kept["phases"] == ["the crash", "resume"]
    assert [step["status"] for step in killed_kept["steps"].values()] == [
        "success"] * 4 + ["running"]                     # validate never got a verdict
    assert killed_kept["cookies_on_disk"] == []          # a hard kill loses the browser's cookies
    assert kept["last"]["steps_rerun"] == ["validate", "persist_session"]
    assert resumed_kept["server_sessions"] == 1          # the saved state came back
    # the login was not re-run at all: the record's success matched the
    # browser that came back, which is the consistency the checkpoint buys
    assert "login" not in resumed_kept["steps_rerun"]
    # and the checkpoint file is still there, digest-verified: the thing
    # the recovery actually stood on
    saved, note = load_state(
        tmp_path / "profiles" / "snapshots" / "crashy-ckpt"
        / f"run-{resumed_kept['run_id']}-login.json")
    assert saved["cookies"] and note["profile"] == "crashy-ckpt"

    # a damaged file: the browser fails to start once, quarantines it and
    # starts again. Met by the session manager: a second try opens it and
    # nothing is "recovered" (a profile that would start is not thrown away)
    manager_first = by["damaged file, the manager first"]
    assert manager_first["phases"] == ["before", "after the manager"]
    on_file = results["manager"]["damaged"]
    assert on_file["health"] == "ok" and on_file["restores"] == 0
    assert on_file["action"].startswith("opened on attempt 2; snapshot ")
    assert manager_first["outcome"] == "completed"

    # met by the workflow: the first start fails inside the first step, and
    # the engine's ordinary retry carries the run
    workflow_first = by["damaged file, the workflow first"]
    assert workflow_first["phases"] == ["before", "as found"]
    _, found = _runs_of(results, "damaged file, the workflow first")
    assert found["completed"] and found["steps"]["open_site"]["attempts"] == 2

    # a profile that will not open: neither retries help, the run fails for
    # good; the manager's restore brings back the session it had
    unopenable = by["profile that will not open"]
    assert unopenable["phases"] == ["before", "as found", "after manager recovery"]
    _, as_found, recovered = _runs_of(results, "profile that will not open")
    assert as_found["status"] == "failed" and as_found["steps"]["open_site"]["attempts"] == 3
    assert results["manager"]["unopenable"]["health"] == "unhealthy"
    assert results["manager"]["unopenable"]["action"] == "restored"
    assert unopenable["outcome"] == "completed" and recovered["completed"]
    assert recovered["trace"]["signed_in_at_start"] is True

    # a check only a person can satisfy: parked twice, done after one person
    gate = by["human gate"]
    assert gate["phases"] == ["first attempt", "resumed, nobody helped",
                              "after one person's help"]
    parked, unhelped, helped = _runs_of(results, "human gate")
    assert parked["status"] == "blocked" and unhelped["status"] == "blocked"
    assert parked["blocked_reason"] == HUMAN_GATE_REASON
    assert parked["steps"]["verify_email"]["status"] == "blocked"
    assert gate["outcome"] == "completed" and helped["completed"]
    assert gate["human_interventions"] == 1
    assert helped["resumed"] and helped["steps_rerun"] == [
        "verify_email", "login", "validate", "persist_session"]
    # with the gate on, a session the site already knows is never asked
    known = by["human gate, a session it already knows"]
    known_run = _runs_of(results, "human gate, a session it already knows")[0]
    assert known["outcome"] == "completed" and known["human_interventions"] == 0
    assert known_run["trace"]["signed_in_at_start"] is True
    assert "login_form_used" not in known_run["trace"]

    # the site refusing logins: failed for good, then resumed at that step
    outage = by["site refuses logins, then recovers"]
    down, up = _runs_of(results, "site refuses logins, then recovers")
    assert down["status"] == "failed" and down["steps"]["login"]["attempts"] == 6
    assert "trust gate" in down["steps"]["login"]["error"]
    assert outage["outcome"] == "completed"
    assert up["resumed"] and up["steps_rerun"] == ["login", "validate", "persist_session"]

    summary = results["summary"]
    assert summary["human_interventions"] == 1
    assert summary["not_completed"] == ["fresh session", "crash mid-run, then resume"]
    assert summary["runs"] == len(results["runs"]) == 27      # every scenario ran
    assert summary["attempts"] == 21 and summary["attempts_completed"] == 18
    # what did not complete: two fresh runs (no profile, by construction),
    # and one run each before a checkpoint resume, a manager recovery, a
    # person's help and a site recovery. The checkpoint-less crash resume
    # is the one interruption recovery could NOT bring home (3 of 3
    # measured) - the reason workflows checkpoint their state
    assert summary["recovery"] == {"needed": 7, "recovered": 4, "rate": 0.571}
    by_recovery = {label: (s["recovery"]["needed"], s["recovery"]["recovered"])
                   for label, s in by.items() if s["recovery"]["needed"]}
    assert by_recovery == {"fresh session": (2, 0), "crash mid-run, then resume": (1, 0),
                           "crash after a checkpoint, then resume": (1, 1),
                           "profile that will not open": (1, 1), "human gate": (1, 1),
                           "site refuses logins, then recovers": (1, 1)}
    table = format_suite(results)
    assert "recovered 1 of 1" in table and "already signed in: no form, no gate" in table


# -- the age experiment on real browsers -------------------------------------------


def test_the_age_experiment_measures_every_clock_at_five_ages(store):
    from browser.experiment import AGES_DAYS, run_age_experiment

    results = asyncio.run(run_age_experiment(store, say=lambda line: None))

    assert [row["requested_age_days"] for row in results["rows"]] == list(AGES_DAYS)
    for row in results["rows"]:
        days = row["requested_age_days"]
        assert row["browser_simulated"]["age_days"] == days      # the page's clock: moved
        assert row["actual_elapsed_s"] < 120                     # real time: seconds
        assert row["server_session"]["age_days"] < 0.02          # the server: never moved
    day1, day30 = results["rows"][0], results["rows"][2]
    assert day1["cookie_expiration"]["aged_restore"]["expired"] == 0
    assert day1["server_session"]["same_session_as_baseline"] is True
    assert day30["cookie_expiration"]["aged_restore"]["expired"] == 1
    assert day30["server_session"]["same_session_as_baseline"] is False
