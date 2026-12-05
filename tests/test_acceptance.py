"""Offline tests for the acceptance workflow: the step logic against a
scripted site, through the real workflow engine and run store.

The real browser path - the numbers, the crash, the manager recovery -
is in test_sessions_live.py.
"""

import asyncio
import json
from collections import deque
from urllib.parse import urlsplit

import pytest

import browser.acceptance as acceptance
from app.database import connect
from app.runs import WorkflowRunStore
from browser.acceptance import (
    HUMAN_GATE_REASON,
    STEP_ORDER,
    WorkflowBrowser,
    build_account_workflow,
    run_account_workflow,
)
from browser.profiles import ProfileStore, claim_profile
from browser.session import Session
from fakes import FakeBrowser, FakeContext, FakePlaywrightHandle
from fleet.engine import StepSpec, WorkflowEngine, WorkflowSpec

USER = "acceptance-user"
BASE = "http://127.0.0.1:8000"
GATE = {"user": USER, "exists": True, "verified": False, "link": None,
        "human_verification": True}


def state(user=USER, *, signed_in=None, exists=True, verified=True,
          session_age_s=30.0, login_min_age_s=2.0):
    return {"user": user, "exists": exists, "verified": verified,
            "signed_in_as": signed_in, "session_age_s": session_age_s,
            "login_min_age_s": login_min_age_s}


def scripted(responses):
    """A fetch_json stand-in handing out ``responses`` in order; the last
    one sticks once the list is exhausted."""
    queue = deque(responses)
    calls = []

    async def fetch(ctx, path):
        calls.append(urlsplit(path).path)
        if len(queue) > 1:
            return queue.popleft()
        return queue[0]

    fetch.calls = calls
    return fetch


@pytest.fixture
def fake_playwright(monkeypatch) -> FakePlaywrightHandle:
    handle = FakePlaywrightHandle()
    monkeypatch.setattr("browser.manager.async_playwright", lambda: handle)
    return handle


def make_ctx(tmp_path, fetch, *, profile=None, **extra):
    store = ProfileStore(tmp_path / "profiles")
    if profile:
        store.create(profile)
    browser = WorkflowBrowser(store, profile)
    # a browser that is already open, as far as the steps are concerned
    browser.session = Session(FakeContext(FakeBrowser(None, headless=True)), timeout_ms=5000)
    browser.launches = 1
    return {"store": store, "profile": profile, "browser": browser,
            "base_url": BASE, "username": USER, "password": "Acceptance-Pass1!",
            "headless": True,
            "fetch_json": fetch, "poll_timeout_s": 0.3, "poll_interval_s": 0.01,
            **extra}


async def execute(ctx, tmp_path, *, spec=None):
    run_store = WorkflowRunStore(connect(str(tmp_path / "runs.db")))
    run_id = await run_store.create_run("acceptance-test")
    status = await WorkflowEngine(run_store).execute(
        run_id, spec or build_account_workflow(), ctx)
    return status, await run_store.get_run(run_id)


def _login_spec():
    return WorkflowSpec(name="login-only", steps=[
        StepSpec(name="login", action=acceptance.step_login, max_attempts=6, backoff_s=0.01)])


# -- single steps -------------------------------------------------------------


def test_signup_navigates_the_form_and_creates_the_account(tmp_path):
    fetch = scripted([state(exists=False), state(exists=True)])
    ctx = make_ctx(tmp_path, fetch)
    asyncio.run(ctx["browser"].session.navigate(f"{BASE}/"))

    result = asyncio.run(acceptance.step_signup(ctx))

    assert result.succeeded
    page = ctx["browser"].session.pages[0]
    assert page.goto_calls[-1][0] == f"{BASE}/signup"
    assert page.fill_calls == [(acceptance.USER_INPUT, USER),
                               (acceptance.PASS_INPUT, "Acceptance-Pass1!")]
    assert page.click_calls == [acceptance.SUBMIT]
    assert fetch.calls == ["/api/state", "/api/state"]
    assert ctx["trace"]["account_existed"] is False


def test_signup_is_skipped_when_the_account_is_already_there(tmp_path):
    fetch = scripted([state(signed_in=USER)])
    ctx = make_ctx(tmp_path, fetch)

    result = asyncio.run(acceptance.step_signup(ctx))

    assert result.succeeded
    assert ctx["browser"].session.pages == ()       # nothing was navigated or filled
    assert fetch.calls == ["/api/state"]
    assert ctx["trace"]["account_existed"] is True


def test_verify_email_follows_the_link_from_the_inbox(tmp_path):
    fetch = scripted([state(verified=False),
                      {"user": USER, "exists": True, "verified": False,
                       "link": "/verify?token=abc"},
                      state(verified=True)])
    ctx = make_ctx(tmp_path, fetch)
    clicked = []

    async def fake_get(url):
        clicked.append(url)
        return None

    ctx["browser"].session.context.request.get = fake_get

    result = asyncio.run(acceptance.step_verify_email(ctx))

    assert result.succeeded
    assert clicked == [f"{BASE}/verify?token=abc"]
    assert fetch.calls == ["/api/state", "/api/inbox", "/api/state"]


def test_verify_without_a_link_fails_the_run(tmp_path):
    fetch = scripted([state(verified=False),
                      {"user": USER, "exists": False, "verified": False, "link": None}])
    ctx = make_ctx(tmp_path, fetch)

    result = asyncio.run(acceptance.step_verify_email(ctx))

    assert result.is_permanent and "no verification link" in result.error


def test_a_code_only_a_person_can_read_parks_the_run(tmp_path):
    fetch = scripted([state(verified=False), GATE])
    ctx = make_ctx(tmp_path, fetch)

    result = asyncio.run(acceptance.step_verify_email(ctx))

    assert result.is_blocked and result.blocked_reason == HUMAN_GATE_REASON
    assert ctx["browser"].session.pages == ()      # nothing was tried


def test_login_waits_out_the_trust_gate_with_engine_retries(tmp_path):
    young = state(signed_in=None, session_age_s=0.5, login_min_age_s=2.0)
    old = state(signed_in=None, session_age_s=2.4, login_min_age_s=2.0)
    accepted = state(signed_in=USER)
    fetch = scripted([young, young, old, accepted, accepted])
    ctx = make_ctx(tmp_path, fetch)

    status, run = asyncio.run(execute(ctx, tmp_path, spec=_login_spec()))

    assert status == "completed"
    login = run["steps"]["login"]
    assert login["attempts"] == 3 and login["status"] == "success"
    # the gate attempts never clicked: the one /login navigation is the accepted attempt's
    assert len(ctx["browser"].session.pages) == 1
    assert [url for url, _ in ctx["browser"].session.pages[0].goto_calls].count(
        f"{BASE}/login") == 1
    assert ctx["trace"]["gate_waits"] == 2 and ctx["trace"]["login_form_used"] is True


def test_login_reports_the_gate_as_a_transient_failure(tmp_path):
    fetch = scripted([state(signed_in=None, session_age_s=0.2, login_min_age_s=30.0)])
    ctx = make_ctx(tmp_path, fetch)

    result = asyncio.run(acceptance.step_login(ctx))

    assert not result.succeeded and not result.is_permanent and not result.is_blocked
    assert "trust gate" in result.error and "0.2s" in result.error


def test_login_after_the_gate_without_success_is_permanent(tmp_path):
    fetch = scripted([state(signed_in=None, session_age_s=30.0),
                      state(signed_in=None, session_age_s=31.0)])
    ctx = make_ctx(tmp_path, fetch)

    result = asyncio.run(acceptance.step_login(ctx))

    assert result.is_permanent and "refused the login" in result.error
    assert ctx["browser"].session.pages[0].click_calls == [acceptance.SUBMIT]


def test_validate_is_the_gate_before_any_success(tmp_path):
    ctx = make_ctx(tmp_path, scripted([state(signed_in=USER)]))
    assert asyncio.run(acceptance.step_validate(ctx)).succeeded

    ctx = make_ctx(tmp_path, scripted([state(signed_in=None)]))
    result = asyncio.run(acceptance.step_validate(ctx))
    assert result.is_permanent and "does not recognize" in result.error


# -- the restart step: the difference between fresh and persistent ------------


def test_a_session_without_a_profile_does_not_survive_the_restart(tmp_path, fake_playwright):
    fetch = scripted([state(signed_in=None)])       # the reopened browser has no cookies
    ctx = make_ctx(tmp_path, fetch, profile=None)

    result = asyncio.run(acceptance.step_persist_session(ctx))

    assert result.is_permanent and "did not survive" in result.error
    # it really did open a second browser: one launch, and no profile directory
    assert len(fake_playwright.playwright.chromium.launch_kwargs) == 1
    assert fake_playwright.playwright.chromium.persistent_calls == []
    assert ctx["browser"].launches == 2
    assert ctx["trace"]["restart_survived"] is False


def test_a_profile_survives_the_restart(tmp_path, fake_playwright):
    fetch = scripted([state(signed_in=USER)])
    ctx = make_ctx(tmp_path, fetch, profile="keeper")

    async def scenario():
        async with claim_profile(ctx["store"], "keeper", purpose="test"):
            return await acceptance.step_persist_session(ctx)

    result = asyncio.run(scenario())

    assert result.succeeded
    launched = fake_playwright.playwright.chromium.persistent_calls
    assert len(launched) == 1 and launched[0][0].endswith("keeper")
    # the restart was an open like any other: recorded in the profile's history
    assert ctx["store"].get("keeper").opens == 1
    assert ctx["browser"].launches == 2


def test_a_restart_needs_the_claim(tmp_path, fake_playwright):
    """launch_profile is not a way around the claim."""
    ctx = make_ctx(tmp_path, scripted([state()]), profile="keeper")

    with pytest.raises(RuntimeError, match="claim"):
        asyncio.run(acceptance.step_persist_session(ctx))
    assert fake_playwright.playwright.chromium.persistent_calls == []


# -- whole runs through the engine --------------------------------------------


def fast_spec():
    """The real definition with the retry backoff shrunk for offline speed."""
    spec = build_account_workflow()
    for step in spec.steps:
        step.backoff_s = 0.01
    return spec


def run_through_engine(tmp_path, fetch, *, profile=None, spec_factory=fast_spec, **extra):
    async def scenario():
        with ProfileStore(tmp_path / "profiles") as store:
            if profile and not any(p.name == profile for p in store.list()):
                store.create(profile)
            run_store = WorkflowRunStore(connect(str(tmp_path / "runs.db")))
            return await run_account_workflow(
                store, run_store=run_store, base_url=BASE, username=USER,
                password="Acceptance-Pass1!", profile=profile, spec_factory=spec_factory,
                fetch_json=fetch, poll_timeout_s=0.3, poll_interval_s=0.01, **extra)

    return asyncio.run(scenario())


FULL_FLOW = [
    state(signed_in=None, exists=False),                    # open_site
    state(signed_in=None, exists=False),                    # signup pre-check
    state(signed_in=None, exists=True),                     # signup poll
    state(signed_in=None, exists=True, verified=False),     # verify pre-check
    {"user": USER, "exists": True, "verified": False, "link": "/verify?token=abc"},
    state(signed_in=None, exists=True, verified=True),      # verify poll
    state(signed_in=None, exists=True, verified=True),      # login pre-check
    state(signed_in=USER),                                  # login poll
    state(signed_in=USER),                                  # validate
    state(signed_in=USER),                                  # persist check
]


def test_a_full_run_over_a_profile_completes(tmp_path, fake_playwright):
    measured = run_through_engine(tmp_path, scripted(FULL_FLOW), profile="runner")

    assert measured["completed"] and measured["status"] == "completed"
    assert {name: step["status"] for name, step in measured["steps"].items()} == {
        name: "success" for name in STEP_ORDER}
    assert measured["duration_s"] >= 0
    assert set(measured) >= {"run_id", "profile", "username", "steps"}
    # opened twice through the profile's own path: the run, then the restart
    assert measured["launches"] == 2
    assert len(fake_playwright.playwright.chromium.persistent_calls) == 2
    assert measured["trace"]["restart_survived"] is True
    assert measured["trace"]["login_form_used"] is True
    assert all(step["duration_s"] is not None for step in measured["steps"].values())


def test_a_fresh_run_fails_at_the_restart_check(tmp_path, fake_playwright):
    responses = FULL_FLOW[:-1] + [state(signed_in=None)]   # the reopened browser: nothing
    measured = run_through_engine(tmp_path, scripted(responses), profile=None)

    assert not measured["completed"]
    assert measured["steps"]["validate"]["status"] == "success"
    assert measured["steps"]["persist_session"]["status"] == "failed"
    assert "did not survive" in measured["steps"]["persist_session"]["error"]
    assert fake_playwright.playwright.chromium.persistent_calls == []


def test_a_run_that_never_gets_in_fails_at_login(tmp_path, fake_playwright):
    responses = FULL_FLOW[:6] + [
        state(signed_in=None, exists=True, verified=True, session_age_s=0.1,
              login_min_age_s=999.0),
    ]
    measured = run_through_engine(tmp_path, scripted(responses), profile="gated")

    assert measured["status"] == "failed"
    login = measured["steps"]["login"]
    assert login["status"] == "failed" and login["attempts"] == 6   # the engine's bound
    assert "trust gate" in login["error"]


def test_a_silent_site_is_a_transient_not_a_success(tmp_path, fake_playwright):
    responses = FULL_FLOW[:6] + [
        state(signed_in=None, exists=True, verified=True, session_age_s=None)]
    measured = run_through_engine(tmp_path, scripted(responses), profile="silent")

    assert measured["status"] == "failed"
    assert measured["steps"]["login"]["attempts"] == 6
    assert "never answered" in measured["steps"]["login"]["error"]  # age None: not the gate


def test_the_parked_run_carries_its_own_reason_and_resumes_after_a_person(
        tmp_path, fake_playwright):
    async def scenario():
        run_store = WorkflowRunStore(connect(str(tmp_path / "runs.db")))
        with ProfileStore(tmp_path / "profiles") as store:
            store.create("gated")
            first = await run_account_workflow(
                store, run_store=run_store, base_url=BASE, username=USER, password="pw",
                profile="gated", spec_factory=fast_spec, poll_timeout_s=0.05,
                fetch_json=scripted([state(signed_in=None, exists=False),
                                     state(verified=False), state(verified=False), GATE]))
            parked = await run_store.get_run(first["run_id"])
            # a person entered the code in the meantime: the site now says verified
            helped = scripted([state(verified=True), state(signed_in=None),
                               state(signed_in=USER)])
            second = await run_account_workflow(
                store, run_store=run_store, base_url=BASE, username=USER, password="pw",
                profile="gated", spec_factory=fast_spec, poll_timeout_s=0.05,
                fetch_json=helped, resume_run_id=first["run_id"])
            return first, parked, second

    first, parked, second = asyncio.run(scenario())

    assert first["status"] == "blocked" and not first["completed"]
    assert first["blocked_reason"] == HUMAN_GATE_REASON
    assert parked["blocked_reason"] == HUMAN_GATE_REASON      # the run says what the step said
    assert second["completed"]
    assert second["steps_rerun"] == ["verify_email", "login", "validate", "persist_session"]


def test_a_failed_run_resumes_at_its_failed_step_when_asked_to(tmp_path, fake_playwright):
    stuck = FULL_FLOW[:6] + [state(signed_in=None, exists=True, verified=True,
                                   session_age_s=0.1, login_min_age_s=999.0)]
    down = run_through_engine(tmp_path, scripted(stuck), profile="outage")
    assert down["status"] == "failed" and down["steps"]["login"]["attempts"] == 6

    # the site recovered (it says signed in from now on), but nothing asked for a retry
    standing = run_through_engine(tmp_path, scripted([state(signed_in=USER)]), profile="outage",
                                  resume_run_id=down["run_id"])
    assert standing["status"] == "failed" and standing["steps_rerun"] == []

    up = run_through_engine(tmp_path, scripted([state(signed_in=USER)]), profile="outage",
                            resume_run_id=down["run_id"], retry_failed=True)

    assert up["completed"]
    # from the failed step on; the three steps before it were not done again
    assert up["steps_rerun"] == ["login", "validate", "persist_session"]
    assert up["steps"]["login"]["attempts"] == 1 and up["steps"]["signup"]["attempts"] == 1


# -- the checkpoint ---------------------------------------------------------------


def fast_checkpoint_spec():
    """The definition with the checkpoint step, backoff shrunk like fast_spec's."""
    spec = build_account_workflow(checkpoint=True)
    for step in spec.steps:
        step.backoff_s = 0.01
    return spec


# -- the checkpoint: the login's state is on disk before it counts -------------


def test_the_checkpoint_is_the_login_step_when_asked_for():
    assert all(step.checkpoint is False
               for step in build_account_workflow().steps)
    login = build_account_workflow(checkpoint=True).step("login")
    assert login.checkpoint is True                     # its success waits for the save


def test_the_checkpoint_hook_saves_the_open_sessions_state(tmp_path, fake_playwright):
    ctx = make_ctx(tmp_path, scripted([state(signed_in=USER)]), profile="keeper")

    async def scenario():
        checkpoint = acceptance._checkpoint_hook(ctx["store"], "keeper", 7, ctx)
        async with claim_profile(ctx["store"], "keeper", purpose="test"):
            await checkpoint("login")
        restore = acceptance._restore_hook(ctx["store"], "keeper")
        return await restore(["login", "persist_session"])

    saved_to = asyncio.run(scenario())

    assert saved_to == "login"                     # the newest of the kept steps
    from browser.profiles import load_state
    saved, note = load_state(acceptance._checkpoint_path(ctx["store"], "keeper", 7, "login"))
    assert saved["cookies"] and note["profile"] == "keeper"
    assert ctx["trace"]["checkpoints"] == 1 and ctx["trace"]["last_checkpoint"] == "login"


def test_the_restore_hook_skips_a_checkpoint_that_fails_validation(
        tmp_path, fake_playwright):
    ctx = make_ctx(tmp_path, scripted([state()]), profile="keeper")

    async def scenario():
        checkpoint = acceptance._checkpoint_hook(ctx["store"], "keeper", 3, ctx)
        async with claim_profile(ctx["store"], "keeper", purpose="test"):
            await checkpoint("login")
        path = acceptance._checkpoint_path(ctx["store"], "keeper", 3, "login")
        data = json.loads(path.read_text(encoding="utf-8"))
        data["cookies"].append({"name": "smuggled", "value": "1"})
        path.write_text(json.dumps(data), encoding="utf-8")   # tampered after the digest
        restore = acceptance._restore_hook(ctx["store"], "keeper")
        return await restore(["login"])

    put_back = asyncio.run(scenario())

    assert put_back is None               # corrupted state is refused, not restored


def test_the_restore_hook_says_so_when_nothing_was_saved(tmp_path):
    ctx = make_ctx(tmp_path, scripted([state()]), profile="keeper")
    restore = acceptance._restore_hook(ctx["store"], "keeper")
    assert asyncio.run(restore(["login"])) is None


def test_a_run_with_a_checkpoint_completes_and_saves_once(tmp_path, fake_playwright):
    measured = run_through_engine(tmp_path, scripted(FULL_FLOW), profile="keeper",
                                  spec_factory=fast_checkpoint_spec)

    assert measured["completed"]
    assert measured["trace"]["checkpoints"] == 1 and measured["trace"]["restart_survived"]
    assert acceptance._marks(measured) == "s" * 6
    expected = (tmp_path / "profiles" / "snapshots" / "keeper"
                / f"run-{measured['run_id']}-login.json")
    assert expected.exists()                            # the login's state is on disk


# -- the summary ---------------------------------------------------------------


def test_the_summary_counts_runs_phases_and_interventions():
    stopping = {"failed": ("persist_session", "the session did not survive the restart"),
                "blocked": ("verify_email", HUMAN_GATE_REASON)}

    def run(scenario, phase, status, *, interventions=0, duration=1.0, sequence=None):
        """A measured run: every step a success, up to the one that stopped it."""
        run.counter += 1
        steps = {name: {"status": "success", "attempts": 1, "error": ""}
                 for name in STEP_ORDER}
        if status != "completed":
            step, error = stopping[status]
            steps[step] = {"status": status, "attempts": 1, "error": error}
            for later in STEP_ORDER[STEP_ORDER.index(step) + 1:]:
                del steps[later]
        return {"run_id": run.counter, "scenario": scenario, "phase": phase,
                "status": status, "completed": status == "completed",
                "duration_s": duration, "human_interventions": interventions,
                "steps": steps, "steps_rerun": [], "sequence": sequence}

    run.counter = 0
    results = {"runs": [
        run("fresh", "run", "failed", duration=4.0),
        run("fresh", "account exists", "failed", duration=2.0),
        run("gate", "first attempt", "blocked", duration=3.0, sequence=9),
        run("gate", "after help", "completed", interventions=1, duration=5.0, sequence=9),
    ]}
    summary = acceptance.summarize(results)["summary"]
    fresh, gate = acceptance.summarize(results)["scenarios"]
    assert fresh["runs"] == 2 and fresh["completed"] == 0 and fresh["outcome"] == "failed"
    assert fresh["completion_rate"] == 0.0 and fresh["duration_s"] == {
        "total": 6.0, "mean": 3.0, "max": 4.0}
    assert gate["outcome"] == "completed" and gate["human_interventions"] == 1
    assert gate["phases"] == ["first attempt", "after help"]
    assert summary["ended"] == {"completed": 1, "failed": 1, "blocked": 0}
    assert summary["not_completed"] == ["fresh"]
    assert summary["runs"] == 4 and summary["runs_completed"] == 1
    assert summary["human_interventions"] == 1
    # an attempt is a run, or a whole go-and-return; recovery counts the
    # attempts where a run did not complete and the attempt ended completed
    assert fresh["sequences"] == 2 and fresh["sequences_completed"] == 0
    assert fresh["recovery"] == {"needed": 2, "recovered": 0}
    assert gate["sequences"] == 1 and gate["sequences_completed"] == 1
    assert gate["sequence_rate"] == 1.0 and gate["recovery"] == {"needed": 1, "recovered": 1}
    assert summary["attempts"] == 3 and summary["attempts_completed"] == 1
    assert summary["recovery"] == {"needed": 3, "recovered": 1, "rate": 0.333}

    report = acceptance.format_suite({
        "scenarios": [fresh, gate], "summary": summary,
        "site": "http://127.0.0.1:1", "trust_gate_s": 1.5, "repeat": 1})
    assert "Scenarios: 2 - ended completed 1, failed 1, blocked 0" in report
    assert "Human interventions: 1" in report
    assert "recovered 1 of 1" in report                      # the gate, after the help
    assert "Recovery: 3 attempts had a run that did not complete; 1 of them ended" in report
    # the marks are the legend's letters, and each line says what happened
    assert "sssssX" in report and "ssssss" in report and "SSSSSS" not in report
    assert "the session did not survive the restart; recovered 0 of 2" in report
