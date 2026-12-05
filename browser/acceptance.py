"""The acceptance workflow: an end-to-end account flow for the local test site.

This is a WorkflowDefinition for the project's own engine
(:class:`fleet.engine.WorkflowEngine` over
:class:`app.runs.WorkflowRunStore`) - the same machinery the signup
workflow runs on, not a side script. Nothing here bypasses the
architecture: the browser is the profile's own, opened through
``claim_profile`` + ``launch_profile`` like any other open, and the
restart the last step performs is a real close-and-open through that
same path.

The steps drive a real browser through the test site's account flow:
visit, sign up, verify through the "inbox" (standing in for an email
link), log in, check the site recognises the session, and - the part a
fresh session cannot pass - close the browser, reopen it, and still be
signed in.

Two things about the site are conditions the workflow does not control,
and a run shows how each is handled:

- the trust rule (a brand-new server session cannot log in until it is
  ``login_min_age_s`` old): the login step reports a transient failure
  and the engine retries with backoff, so the wait shows up as attempts
  and elapsed time;
- a one-time code that only a person can read: the step reports the run
  BLOCKED with that reason. Nothing in the tool solves it; the run stays
  parked until a person acts, and the resume after that completes.

:func:`run_acceptance_suite` measures all of this across fresh,
persistent, aged, crashed, damaged and gated sessions, and reports per
scenario: completion, times, interventions, recovery and failure reasons.
"""

import asyncio
import logging
import os
import secrets
import shutil
import subprocess
import sys
import time
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext
from datetime import timedelta
from functools import partial
from pathlib import Path

from browser.manager import BrowserManager
from browser.profiles import (
    ProfileStore,
    capture_snapshot,
    claim_profile,
    launch_profile,
    open_profile,
    restore,
    restore as restore_state,
    snapshot,
)
from fleet.engine import StepResult, StepSpec, WorkflowSpec, WorkflowEngine

logger = logging.getLogger(__name__)

USER_INPUT = 'input[name="user"]'
PASS_INPUT = 'input[name="pass"]'
CODE_INPUT = 'input[name="code"]'
SUBMIT = "form button"
STEP_ORDER = ("open_site", "signup", "verify_email", "login", "validate", "persist_session")
HUMAN_GATE_REASON = (
    "the site asks for a one-time code it shows only on its own console; "
    "a person has to read it and enter it")
ENVIRONMENT_SCRIPT = "() => ({user_agent: navigator.userAgent, language: navigator.language})"


# -- the run's browser ----------------------------------------------------------


class WorkflowBrowser:
    """The browser a workflow run uses, opened the way every open is.

    A run on a profile holds the claim for its whole duration
    (:func:`browser.profiles.claim_profile`) and launches through
    :func:`browser.profiles.launch_profile`, so a restart - close the
    browser, open it again - is still checked and recorded like any other
    open. A run without a profile gets a fresh, throwaway browser each
    time, which is why a fresh session cannot pass a restart.
    ``launches`` counts them.
    """

    def __init__(self, store: ProfileStore, profile: str | None, *,
                 headless: bool = True, reason: str = "acceptance"):
        self.store = store
        self.profile = profile
        self.headless = headless
        self.reason = reason
        self.session = None
        self.launches = 0
        self._stack: AsyncExitStack | None = None

    async def open(self):
        """The current browser, launched if this is the first call."""
        if self.session is None:
            await self._launch()
        return self.session

    async def restart(self):
        """Close the browser and open it again on the same profile."""
        await self.close()
        return await self._launch()

    async def close(self) -> None:
        stack, self.session, self._stack = self._stack, None, None
        if stack is not None:
            await stack.aclose()

    async def _launch(self):
        stack = AsyncExitStack()
        try:
            if self.profile:
                _, self.session = await stack.enter_async_context(launch_profile(
                    self.store, self.profile, reason=self.reason, headless=self.headless))
            else:
                manager = await stack.enter_async_context(
                    BrowserManager(headless=self.headless, shared=True))
                self.session = await manager.new_session()
        except BaseException:
            await stack.aclose()
            raise
        self._stack = stack
        self.launches += 1
        return self.session


def _trace(ctx) -> dict:
    return ctx.setdefault("trace", {})


async def _fetch_json(ctx, path: str) -> dict:
    """The site's JSON API, through the session's own request context (so
    it carries the session's cookies, like a page's fetch would)."""
    session = await ctx["browser"].open()
    response = await session.context.request.get(ctx["base_url"] + path)
    return await response.json()


def _fetch(ctx):
    return ctx.get("fetch_json") or _fetch_json


async def _page(ctx, path: str):
    """The session's first page, loaded to ``path``: one profile runs in
    one tab, so the steps never open a second one."""
    session = await ctx["browser"].open()
    page = session.pages[0] if session.pages else None
    return await session.navigate(ctx["base_url"] + path, page=page)


async def _poll(ctx, path: str, until, timeout_s: float | None = None) -> dict | None:
    """Fetch ``path`` until ``until(data)`` is true or the time is up."""
    fetch = _fetch(ctx)
    deadline = time.monotonic() + (timeout_s if timeout_s is not None
                                   else ctx.get("poll_timeout_s", 5.0))
    while True:
        data = await fetch(ctx, path)
        if until(data):
            return data
        if time.monotonic() >= deadline:
            return None
        await asyncio.sleep(ctx.get("poll_interval_s", 0.1))


# -- step actions -----------------------------------------------------------


# _crash_now prints the run id and then HOLDS - it does not exit. The
# parent kills the tree the moment it reads the id, so the browser dies
# mid-step with the process: a real hard kill. (An os._exit here would
# leave the browser to Playwright's driver, which closes it CLEANLY about
# a second later - a graceful shutdown wearing a crash costume; verified
# both ways against what the profile holds on disk.)
CRASH_HOLD_S = 600


def _crash_now(ctx, step: str) -> None:
    """Hold at the start of ``step`` for the parent to kill the tree."""
    if ctx.get("crash_after") == step:
        print(ctx["run_id"], flush=True)
        time.sleep(CRASH_HOLD_S)


async def step_open_site(ctx) -> StepResult:
    """Load the site's home page. This is what starts the server session."""
    page = await _page(ctx, "/")
    _trace(ctx)["environment"] = await page.evaluate(ENVIRONMENT_SCRIPT)
    state = await _fetch(ctx)(ctx, f"/api/state?user={ctx['username']}")
    _trace(ctx)["server_session_age_s"] = state.get("session_age_s")
    if state.get("session_age_s") is None:
        return StepResult.transient("the site did not start a server session")
    return StepResult.ok()


async def step_signup(ctx) -> StepResult:
    """Create the account - unless this session already has it."""
    user = ctx["username"]
    state = await _fetch(ctx)(ctx, f"/api/state?user={user}")
    if state["signed_in_as"] == user or state["exists"]:
        _trace(ctx)["account_existed"] = True
        return StepResult.ok()          # the account is already there; login decides
    page = await _page(ctx, "/signup")
    await page.fill(USER_INPUT, user)
    await page.fill(PASS_INPUT, ctx["password"])
    await page.click(SUBMIT)
    final = await _poll(ctx, f"/api/state?user={user}", lambda data: data["exists"])
    if final is None:
        return StepResult.transient("the site never recorded the account")
    _trace(ctx)["account_existed"] = False
    return StepResult.ok()


async def step_verify_email(ctx) -> StepResult:
    """Follow the verification link from the inbox (the email stand-in).

    When the site asks for a code only a person can read, the run is
    parked as BLOCKED with that reason: it is not a failure and it is not
    something the tool can finish on its own.
    """
    user = ctx["username"]
    state = await _fetch(ctx)(ctx, f"/api/state?user={user}")
    if state["verified"] or state["signed_in_as"] == user:
        return StepResult.ok()
    inbox = await _fetch(ctx)(ctx, f"/api/inbox?user={user}")
    if inbox.get("human_verification"):
        return StepResult.blocked(HUMAN_GATE_REASON)
    if not inbox.get("link"):
        return StepResult.permanent("the inbox holds no verification link for this account")
    await ctx["browser"].session.context.request.get(ctx["base_url"] + inbox["link"])
    final = await _poll(ctx, f"/api/state?user={user}", lambda data: data["verified"])
    if final is None:
        return StepResult.transient("the site never recorded the verification")
    return StepResult.ok()


async def step_login(ctx) -> StepResult:
    """Log in. The site's trust gate (a too-young server session) is a
    transient failure reported before anything is clicked: the engine
    retries with backoff, the session ages in real time, and the wait
    lands in the measurements as attempts and elapsed time."""
    _crash_now(ctx, "login")
    user = ctx["username"]
    fetch = _fetch(ctx)
    state = await fetch(ctx, f"/api/state?user={user}")
    trace = _trace(ctx)
    if state["signed_in_as"] == user:
        trace["signed_in_at_start"] = True
        return StepResult.ok()
    trace.setdefault("signed_in_at_start", False)
    if not state["exists"]:
        return StepResult.permanent("the account does not exist to log into")
    if (state["session_age_s"] is not None
            and state["session_age_s"] < state["login_min_age_s"]):
        trace["gate_waits"] = trace.get("gate_waits", 0) + 1
        return StepResult.transient(
            f"trust gate: the server session is {state['session_age_s']:.1f}s old, "
            f"the site wants {state['login_min_age_s']:.1f}s before a login")
    trace["login_form_used"] = True
    page = await _page(ctx, "/login")
    await page.fill(USER_INPUT, user)
    await page.fill(PASS_INPUT, ctx["password"])
    await page.click(SUBMIT)

    def accepted(data):
        return data["signed_in_as"] == user

    def refused_for_good(data):
        return (data["session_age_s"] is not None
                and data["session_age_s"] >= data["login_min_age_s"]
                and not accepted(data))

    final = await _poll(ctx, f"/api/state?user={user}",
                        lambda data: accepted(data) or refused_for_good(data))
    if final is None:
        return StepResult.transient("the site never answered the login")
    if accepted(final):
        return StepResult.ok()
    return StepResult.permanent("the site refused the login (wrong password or unverified)")


async def step_validate(ctx) -> StepResult:
    """The gate before any success: the site must recognize the session."""
    _crash_now(ctx, "validate")
    state = await _fetch(ctx)(ctx, f"/api/state?user={ctx['username']}")
    if state["signed_in_as"] == ctx["username"]:
        return StepResult.ok()
    return StepResult.permanent(
        f"the site does not recognize the session (signed_in_as={state['signed_in_as']!r})")


async def step_persist_session(ctx) -> StepResult:
    """Close the browser and reopen it: the session must still be there.

    A fresh session (no profile) cannot pass this step - that is the
    measurable difference the acceptance run exists to show, not a bug.
    """
    await ctx["browser"].restart()
    state = await _fetch(ctx)(ctx, f"/api/state?user={ctx['username']}")
    survived = state["signed_in_as"] == ctx["username"]
    _trace(ctx)["restart_survived"] = survived
    if survived:
        return StepResult.ok()
    return StepResult.permanent(
        "the session did not survive the browser restart "
        f"(signed_in_as={state['signed_in_as']!r})")


# -- definition --------------------------------------------------------------


def build_account_workflow(*, max_attempts: int = 3, backoff_s: float = 0.5,
                           checkpoint: bool = False) -> WorkflowSpec:
    """The acceptance workflow: account flow plus the restart check.

    With ``checkpoint`` the login is a checkpoint step: its success is
    recorded only after the engine's ``ctx["checkpoint"]`` hook saved the
    browser's state to durable storage, so a hard kill after it cannot
    leave the record claiming a session the browser no longer has.

    ``backoff_s`` is the login step's retry delay (times the attempt
    number), i.e. how long the run is prepared to wait out the site's
    trust gate: six attempts at 0.5s cover a gate of about 7s.
    """
    return WorkflowSpec(name="acceptance", steps=[
        StepSpec(name="open_site", action=step_open_site, max_attempts=max_attempts),
        StepSpec(name="signup", action=step_signup, max_attempts=max_attempts),
        StepSpec(name="verify_email", action=step_verify_email, max_attempts=max_attempts),
        StepSpec(name="login", action=step_login, max_attempts=6, backoff_s=backoff_s,
                 checkpoint=checkpoint),
        StepSpec(name="validate", action=step_validate, max_attempts=2),
        StepSpec(name="persist_session", action=step_persist_session, max_attempts=1),
    ])


def _timed(spec: WorkflowSpec, trace: dict) -> WorkflowSpec:
    """The same spec with every step's action wrapped in a clock: the
    engine records outcomes and attempts, not durations, so the run
    times the steps itself. Times are summed per step over the attempts."""
    def wrapped(step: StepSpec) -> StepSpec:
        action = step.action

        async def timed(ctx):
            started = time.monotonic()
            try:
                return await action(ctx)
            finally:
                spent = trace.setdefault("step_s", {})
                spent[step.name] = round(spent.get(step.name, 0.0) + time.monotonic() - started, 2)

        return StepSpec(name=step.name, action=timed, max_attempts=step.max_attempts,
                        backoff_s=step.backoff_s, checkpoint=step.checkpoint)

    return WorkflowSpec(name=spec.name, steps=[wrapped(step) for step in spec.steps])


# -- the runner ---------------------------------------------------------------


@asynccontextmanager
async def _claim(store: ProfileStore, profile: str | None):
    if profile:
        async with claim_profile(store, profile, purpose="acceptance") as held:
            yield held
    else:
        yield None


async def run_account_workflow(
    store: ProfileStore,
    *,
    run_store,
    base_url: str,
    username: str,
    password: str,
    profile: str | None = None,
    headless: bool = True,
    crash_after: str | None = None,
    resume_run_id: int | None = None,
    retry_failed: bool = False,
    spec_factory=build_account_workflow,
    **ctx_extras,
) -> dict:
    """Run the acceptance workflow once, through the engine, and measure it.

    ``profile=None`` runs with a fresh session (no profile). With
    ``resume_run_id`` the engine resumes an interrupted run from its
    first non-success step (``retry_failed`` also resumes a FAILED run,
    at the failed step). ``spec_factory`` builds the WorkflowSpec; tests
    shrink the retry backoff, real runs get the real one. The result
    carries the run's status, every step's outcome, attempts and time,
    which steps this execution had to run again, the wall-clock
    duration, and what the steps observed (``trace``).
    """
    browser = WorkflowBrowser(store, profile, headless=headless)
    trace: dict = {}
    ctx = {
        "store": store, "profile": profile, "browser": browser, "trace": trace,
        "base_url": base_url, "username": username, "password": password,
        "headless": headless, "crash_after": crash_after, **ctx_extras,
    }
    started = time.monotonic()
    if resume_run_id is None:
        run_id = await run_store.create_run(f"acceptance:{profile or 'fresh'}")
    else:
        run_id = resume_run_id
    ctx["run_id"] = run_id
    before = (await run_store.get_run(run_id)) or {}
    if profile:
        ctx["checkpoint"] = _checkpoint_hook(store, profile, run_id, ctx)
        ctx["restore"] = _restore_hook(store, profile)
    spec = _timed(spec_factory(), trace)

    async with _claim(store, profile):
        try:
            status = await WorkflowEngine(run_store).execute(
                run_id, spec, ctx, retry_failed=retry_failed)
        finally:
            await browser.close()
    after = await run_store.get_run(run_id)
    return _measured(run_id, status, before, after, time.monotonic() - started,
                     browser, trace, username, resumed=resume_run_id is not None)


def _checkpoint_hook(store: ProfileStore, profile: str, run_id: int, ctx: dict):
    """The engine's ``ctx["checkpoint"]``: save the open browser's state
    to a per-run file, named for the step it belongs to."""
    async def checkpoint(step: str) -> None:
        session = await ctx["browser"].open()
        if not session.pages:                  # a real browser has one; make sure there is a page
            await session.new_page()
        await capture_snapshot(
            store, store.get(profile), session,
            path=_checkpoint_path(store, profile, run_id, step), kind="checkpoint")
        _trace(ctx)["checkpoints"] = _trace(ctx).get("checkpoints", 0) + 1
        _trace(ctx)["last_checkpoint"] = step
    return checkpoint


def _checkpoint_path(store: ProfileStore, profile: str, run_id: int, step: str) -> Path:
    return Path(store.root) / "snapshots" / profile / f"run-{run_id}-{step}.json"


def _restore_hook(store: ProfileStore, profile: str):
    """The engine's ``ctx["restore"]``: put the browser back into the
    newest saved checkpoint of the steps the record calls successful, and
    say which one it was (None: nothing could be put back)."""
    async def restore(kept: list) -> str | None:
        folder = Path(store.root) / "snapshots" / profile
        newest = None
        for path in sorted(folder.glob("run-*-*.json")):
            step = path.stem.split("-", 2)[-1]
            if step in kept:
                newest = (path, step)          # sorted order: the last match is newest
        if newest is None:
            return None
        path, step = newest
        try:
            await restore_state(store, profile, path)
        except (ValueError, OSError) as exc:
            logger.warning("Checkpoint %s failed validation (%s); nothing is put back.",
                           path.name, exc)
            return None
        return step
    return restore


def _measured(run_id: int, status: str, before: dict, after: dict, duration_s: float,
              browser: WorkflowBrowser, trace: dict, username: str, *, resumed: bool) -> dict:
    steps, rerun = {}, []
    spent = trace.get("step_s", {})
    for name, step in after["steps"].items():      # stored in the order they ran
        steps[name] = {
            "status": step["status"], "attempts": step["attempts"],
            "error": (step.get("error") or "").splitlines()[0] if step.get("error") else "",
            "duration_s": spent.get(name),
        }
        if resumed and before.get("steps", {}).get(name, {}).get("at") != step.get("at"):
            rerun.append(name)        # only a resumed run can re-run a step
    return {
        "run_id": run_id, "profile": browser.profile or "fresh", "username": username,
        "status": status, "completed": status == "completed",
        "duration_s": round(duration_s, 2),
        "launches": browser.launches,
        "steps": steps, "steps_rerun": rerun, "resumed": resumed, "trace": trace,
        "blocked_reason": after.get("blocked_reason", "") if status == "blocked" else "",
    }


# -- the suite ----------------------------------------------------------------


async def run_acceptance_suite(
    store: ProfileStore,
    *,
    run_store,
    db_path: str,
    login_min_age_s: float = 1.5,
    ages=(1, 30, 90, 365),
    repeat: int = 1,
    headless: bool = True,
    crash_command=None,
    human_gate: bool = True,
    outage: bool = True,
    say=None,
) -> dict:
    """Measure the workflow across every kind of session, end to end.

    All scenarios share one site process, so server-side accounts and
    sessions are continuous - what differs is only what the browser
    brings with it. ``repeat`` runs every scenario that many times,
    each on a fresh browser or profile, so the rates are rates.
    ``db_path`` is the workflow-run database (the crash subprocess
    shares it); ``crash_command`` runs the crash scenario in another
    process and returns the interrupted run id (None skips it).

    The result holds every run (``runs``, each tagged with its scenario
    and phase), the scenarios aggregated out of them (``scenarios``), the
    totals (``summary``) and what the session manager did about each broken
    profile (``manager``, by profile name).
    """
    say = say or (lambda line: None)
    from .session_manager import DEFAULT_POLICY, ManagerConfig, ProfileSpec, SessionManager
    from .testsite import LocalTestSite

    if repeat < 1:
        raise ValueError("repeat must be at least 1")
    results: dict = {"runs": [], "ages": list(ages), "repeat": repeat}
    password = "Acceptance-Pass1!"

    async def run(label, *, phase=None, profile=None, username=None, interventions=0,
                  sequence=None, **kw) -> dict:
        user = username or f"{_slug(label)}-{secrets.token_hex(3)}"
        measured = await run_account_workflow(
            store, run_store=run_store, base_url=site.base_url, username=user,
            password=password, profile=profile, headless=headless, **kw)
        return record(measured, label, phase=phase, interventions=interventions,
                      sequence=sequence)

    def record(measured: dict, label: str, *, phase=None, interventions=0,
               sequence=None) -> dict:
        measured.update({"scenario": label, "phase": phase or "run",
                         "human_interventions": interventions,
                         # the runs of one go-and-return share a number
                         "sequence": measured["run_id"] if sequence is None else sequence})
        results["runs"].append(measured)
        say(f"  {label:<40} {measured['status']:<11} {measured['duration_s']:>6.2f}s  "
            f"{_marks(measured)}")
        return measured

    with LocalTestSite(login_min_age_s=login_min_age_s) as site:
        results["site"] = site.base_url
        results["trust_gate_s"] = login_min_age_s
        say(f"Local test site {site.base_url} - trust gate {login_min_age_s:.1f}s, "
            f"repeat {repeat}")

        # fresh sessions: a throwaway browser each, nothing carried between runs
        for _ in range(repeat):
            fresh = await run("fresh session")
            await run("fresh session", phase="account exists", username=fresh["username"])

        # one persistent profile: the first run does the whole flow
        store.create("persistent")
        first = await run("persistent profile", phase="first run", profile="persistent")
        snapshot_path = store.root / "snapshots" / "persistent" / "acceptance.json"
        snap = await snapshot(store, "persistent", snapshot_path, headless=headless)
        say(f"  snapshot of 'persistent': {snap['cookies']} cookie(s) -> {snapshot_path.name}")
        for _ in range(repeat):
            await run("persistent profile", phase="again", profile="persistent",
                      username=first["username"])

        # the same signed-in state, restored N days older
        for days in ages:
            for n in range(repeat):
                name = f"aged-{days}d" if repeat == 1 else f"aged-{days}d-{n + 1}"
                store.create(name)
                aged = await restore(store, name, snapshot_path,
                                     age=timedelta(days=days), headless=headless)
                measured = await run(f"restored, {days}d older", profile=name,
                                     username=first["username"])
                measured["restored"] = {"cookies": aged["cookies"], "expired": aged["expired"]}

        # a profile with its own environment: the options are the profile's
        agent = "ToolintheworksAcceptance/1.0 (local test site only)"
        store.create("other-environment", launch_options={
            "locale": "de-DE", "viewport": {"width": 800, "height": 600}, "user_agent": agent})
        env = await run("persistent profile, configured environment",
                        phase="first run", profile="other-environment")
        await run("persistent profile, configured environment", phase="again",
                  profile="other-environment", username=env["username"])

        # recovery: every scenario below starts from a fresh profile for each
        # repeat, so a rate over them is a rate over the same situation
        policy = {**DEFAULT_POLICY, "maintain_every_s": 3600.0}
        results["manager"] = {}

        async def manager_round(name, trigger):
            manager = SessionManager(store, ManagerConfig(
                poll_interval_s=30, concurrency=1,
                profiles=(ProfileSpec(name=name, policy=policy,
                                      health_url=site.base_url + "/"),)),
                headless=headless, say=lambda line: None)
            manager.reconcile()                    # the profile gets the manager's rules
            outcome = await manager.maintain(store.get(name), trigger=trigger)
            say(f"  session manager on '{name}': {outcome['health']} ({outcome['action']})")
            results["manager"][name] = {
                "health": outcome["health"], "action": outcome["action"],
                "error": outcome["error"], "restores": store.get(name).restores}
            return outcome

        async def damage(name):
            """A damaged top-level file: the browser fails to start once,
            quarantines it, and starts again the next time."""
            (store.root / name / "Local State").write_text("this is not a profile",
                                                           encoding="utf-8")

        for n in range(repeat):
            tag = "" if repeat == 1 else f"-{n + 1}"

            # a crash mid-run in another process (the browser dies with it),
            # then the resume
            if crash_command is not None:
                # twice: once right after a step began - whether the session
                # cookie is then on disk is not something to rely on (the
                # browser writes cookies late, and only a clean close writes
                # them at once) - and once after a checkpoint, which did put
                # it on disk. What was on disk is looked at before the resume
                for label, suffix, at, kept in (
                        ("crash mid-run, then resume", "", "login", False),
                        ("crash after a checkpoint, then resume", "-ckpt", "validate", True)):
                    name = f"crashy{tag}{suffix}"
                    store.create(name)
                    crash_user = f"crashy-{secrets.token_hex(3)}"
                    sessions = site.session_count
                    run_id = await crash_command(
                        site.base_url, str(store.root), db_path, name, crash_user, password,
                        crash_after=at, checkpoint=kept)
                    # the run that was cut off is part of this: what the
                    # store holds of it, read back before the resume changes it
                    cut_off = await _interrupted_run(run_store, run_id, name, crash_user)
                    cut_off["cookies_on_disk"] = await cookies_on_disk(
                        store, name, site.base_url, headless=headless)
                    record(cut_off, label, phase="the crash", sequence=n)
                    resumed = await run(label, phase="resume", profile=name,
                                        username=crash_user, resume_run_id=run_id,
                                        sequence=n, spec_factory=partial(
                                            build_account_workflow, checkpoint=kept))
                    resumed["interrupted_run_id"] = run_id
                    resumed["server_sessions"] = site.session_count - sessions
                    say(f"  {label}: on disk after the kill: {cut_off['cookies_on_disk']}; "
                        f"the site started {resumed['server_sessions']} server session(s)")

            # a damaged file, met by the session manager: a second try opens
            # the profile, and nothing is "recovered" (a profile that would
            # start is not thrown away)
            name, user = f"damaged{tag}", f"damaged-{secrets.token_hex(3)}"
            store.create(name)
            await run("damaged file, the manager first", phase="before", profile=name,
                      username=user)
            await snapshot(store, name, store.root / "snapshots" / name / "before.json",
                           headless=headless)
            await damage(name)
            await manager_round(name, "acceptance")
            await run("damaged file, the manager first", phase="after the manager",
                      profile=name, username=user)

            # met by the workflow instead: the first start fails inside the
            # first step, and the engine's ordinary retry carries the run
            name, user = f"self-healing{tag}", f"selfhealing-{secrets.token_hex(3)}"
            store.create(name)
            await run("damaged file, the workflow first", phase="before", profile=name,
                      username=user)
            await snapshot(store, name, store.root / "snapshots" / name / "before.json",
                           headless=headless)
            await damage(name)
            await run("damaged file, the workflow first", phase="as found", profile=name,
                      username=user)

            # a profile that will not open at all (its place is taken by a
            # file): no retry helps, the run fails for good, and only the
            # manager's recovery brings it back
            name, user = f"unopenable{tag}", f"unopenable-{secrets.token_hex(3)}"
            store.create(name)
            await run("profile that will not open", phase="before", profile=name,
                      username=user)
            await snapshot(store, name, store.root / "snapshots" / name / "before.json",
                           headless=headless)
            shutil.rmtree(store.root / name)
            (store.root / name).write_text("not a folder", encoding="utf-8")
            await run("profile that will not open", phase="as found", profile=name,
                      username=user, sequence=n)
            await manager_round(name, "acceptance")
            await run("profile that will not open", phase="after manager recovery",
                      profile=name, username=user, sequence=n)

            # a check only a person can satisfy: parked, still parked when
            # nothing changed, then done after one intervention (the harness
            # playing the person at the keyboard). A session the site already
            # knows is not asked in the first place.
            if human_gate:
                site.human_verification = True
                name, gate_user = f"gated{tag}", f"gated-{secrets.token_hex(3)}"
                store.create(name)
                parked = await run("human gate", phase="first attempt", profile=name,
                                   username=gate_user, sequence=n)
                await run("human gate", phase="resumed, nobody helped", profile=name,
                          username=gate_user, sequence=n, resume_run_id=parked["run_id"])
                await run("human gate, a session it already knows", phase="gate on",
                          profile="persistent", username=first["username"])
                code = site.human_code(gate_user)
                await human_enters_code(store, name, site.base_url, gate_user, code,
                                        headless=headless)
                site.human_verification = False
                await run("human gate", phase="after one person's help", profile=name,
                          username=gate_user, sequence=n, resume_run_id=parked["run_id"],
                          interventions=1)

            # the site refuses logins (an outage): the run fails for good,
            # then resumes at the failed step once the site recovers
            if outage:
                store.create(f"outage{tag}")
                site.login_min_age_s = 1_000_000.0
                try:
                    down = await run("site refuses logins, then recovers",
                                     phase="the outage", profile=f"outage{tag}",
                                     spec_factory=partial(build_account_workflow, backoff_s=0.3),
                                     sequence=n)
                finally:
                    site.login_min_age_s = login_min_age_s
                await run("site refuses logins, then recovers", phase="after recovery",
                          profile=f"outage{tag}", username=down["username"],
                          resume_run_id=down["run_id"], retry_failed=True, sequence=n)

        results.update(summarize(results))
    return results


async def human_enters_code(store: ProfileStore, profile: str, base_url: str, username: str,
                            code: str, *, headless: bool = True) -> None:
    """Stand in for the person at the keyboard - a manual intervention,
    never something the tool did by itself.

    The code exists only on the site's console (``LocalTestSite.human_code``);
    no route a browser can reach hands it out. This reads it the way a
    person would and types it into the page the site offers them.
    """
    async with open_profile(store, profile,
                            reason="a person enters the code (simulated)") as (_, session):
        page = session.pages[0] if session.pages else None
        page = await session.navigate(base_url + "/verify", page=page)
        await page.fill(USER_INPUT, username)
        await page.fill(CODE_INPUT, code)
        await page.click(SUBMIT)


async def cookies_on_disk(store: ProfileStore, profile: str, base_url: str, *,
                          headless: bool = True) -> list[str]:
    """The cookies a profile holds on disk, by name: what a browser that
    was killed hard left behind, seen by opening the profile once."""
    async with open_profile(store, profile, reason="look at what is on disk",
                            headless=headless) as (_, session):
        return sorted(cookie["name"] for cookie in await session.context.cookies(base_url))


async def _interrupted_run(run_store, run_id: int, profile: str | None,
                           username: str) -> dict:
    """What the store holds of a run that was cut off - the one the crash
    subprocess was working on. Its finished steps are there; the step it
    died in never got a verdict, so that step reads "running" and the run
    "interrupted". The time is up to the last step that was written."""
    run = await run_store.get_run(run_id) or {}
    stored = run.get("steps", {})
    steps = {name: {"status": step["status"], "attempts": step["attempts"],
                    "error": ((step.get("error") or "").splitlines() or [""])[0],
                    "duration_s": None}
             for name, step in stored.items()}
    stamps = [step["at"] for step in stored.values() if step.get("at")]
    started = run.get("created_at")
    return {
        "run_id": run_id, "profile": profile or "fresh", "username": username,
        "status": "interrupted", "completed": False,
        "error": "the process was killed mid-run",
        "duration_s": round(max(stamps) - started, 2) if stamps and started else 0.0,
        "launches": 1, "steps": steps, "steps_rerun": [], "resumed": False,
        "trace": {},
    }


def _slug(text: str) -> str:
    return "".join(ch if ch.isalnum() else "-" for ch in text.lower()).strip("-")


_MARKS = {"success": "s", "failed": "X", "blocked": "B", "running": "r"}


def _marks(measured: dict) -> str:
    """One letter per step: s=success, .=not reached, X=failed, B=blocked."""
    return "".join(_MARKS.get(step["status"], "?") for step in measured["steps"].values())


def _failure_reasons(run: dict) -> list[str]:
    reasons = [step["error"] for step in run["steps"].values()
               if step["status"] in ("failed", "blocked") and step["error"]]
    return reasons + ([run["error"]] if run.get("error") else [])


def _sequences(runs: list[dict]) -> list[list[dict]]:
    """The runs of one scenario, grouped into the attempts they belong to.

    A plain run is an attempt of one. The phases of one go-and-return - a
    crash and its resume, an outage and its recovery, a parked run before
    and after a person helped - share a ``sequence`` number.
    """
    order: dict = {}
    for run in runs:
        key = run.get("sequence")
        if key is None:
            key = run.get("run_id", id(run))
        order.setdefault(key, []).append(run)
    return list(order.values())


def _rate(done: int, of: int):
    return round(done / of, 3) if of else None


def summarize(results: dict) -> dict:
    """Every run grouped into its scenario, then the totals.

    Returns ``{"scenarios": [...], "summary": {...}}``.

    A scenario's ``outcome`` is where its last attempt ended: completed,
    failed or blocked. ``runs``/``completed`` count runs, which for a
    go-and-return counts phases (a crash and its resume are two runs).
    ``sequences``/``sequences_completed`` count attempts - a go-and-return
    counts once - and ``sequence_rate`` is the share of them that ended
    completed: the completion rate to quote. ``recovery`` counts the
    attempts in which a run did not complete, and how many of those ended
    completed anyway.
    """
    groups: dict[str, list[dict]] = {}
    for run in results["runs"]:
        groups.setdefault(run["scenario"], []).append(run)
    scenarios = []
    for label, runs in groups.items():
        attempts = _sequences(runs)
        ended = [attempt[-1]["status"] for attempt in attempts]
        interrupted = [attempt for attempt in attempts
                       if any(not run["completed"] for run in attempt)]
        recovered = sum(1 for attempt in interrupted if attempt[-1]["completed"])
        total = sum(run["duration_s"] for run in runs)
        scenarios.append({
            "scenario": label,
            "runs": len(runs),
            "completed": sum(1 for run in runs if run["completed"]),
            "completion_rate": _rate(sum(run["completed"] for run in runs), len(runs)),
            "sequences": len(attempts),
            "sequences_completed": ended.count("completed"),
            "sequence_rate": _rate(ended.count("completed"), len(attempts)),
            "outcome": runs[-1]["status"],
            "phases": [run["phase"] for run in runs],
            "human_interventions": sum(run.get("human_interventions", 0) for run in runs),
            "recovery": {"needed": len(interrupted), "recovered": recovered},
            "duration_s": {"total": round(total, 2), "mean": round(total / len(runs), 2),
                           "max": round(max(run["duration_s"] for run in runs), 2)},
            "failure_reasons": sorted({reason for run in runs
                                       for reason in _failure_reasons(run)}),
            "last": runs[-1],
        })
    runs = results["runs"]
    outcomes = [s["outcome"] for s in scenarios]
    needed = sum(s["recovery"]["needed"] for s in scenarios)
    recovered = sum(s["recovery"]["recovered"] for s in scenarios)
    total = sum(run["duration_s"] for run in runs)
    attempts = sum(s["sequences"] for s in scenarios)
    return {
        "scenarios": scenarios,
        "summary": {
            "scenario_count": len(scenarios),
            "ended": {"completed": outcomes.count("completed"),
                      "failed": outcomes.count("failed"),
                      "blocked": outcomes.count("blocked")},
            "not_completed": [s["scenario"] for s in scenarios
                              if s["outcome"] != "completed"],
            "runs": len(runs),
            "runs_completed": sum(1 for run in runs if run["completed"]),
            "attempts": attempts,
            "attempts_completed": sum(s["sequences_completed"] for s in scenarios),
            "human_interventions": sum(run.get("human_interventions", 0) for run in runs),
            "recovery": {"needed": needed, "recovered": recovered,
                         "rate": _rate(recovered, needed)},
            "duration_s": {"total": round(total, 2),
                           "mean": round(total / len(runs), 2) if runs else None,
                           "max": round(max((run["duration_s"] for run in runs), default=0.0),
                                        2)},
        },
    }


def _what_happened(run: dict) -> str:
    """How a completed run went, from what its steps observed."""
    trace = run.get("trace") or {}
    opened = run["steps"].get("open_site") or {}
    if opened.get("status") == "success" and opened.get("attempts", 1) > 1:
        return (f"the browser did not start at the first try; the engine's retry "
                f"carried the run ({opened['attempts']} attempts on open_site)")
    waits = trace.get("gate_waits", 0)
    if run.get("restored") is not None:
        # "cookies" counts the ones the age left; "expired" the ones it took
        gone, kept = run["restored"]["expired"], run["restored"]["cookies"]
        lost = f"{gone} of {gone + kept} cookies had expired"
        if trace.get("signed_in_at_start"):
            return f"{lost}: still signed in"
        return f"{lost}: signed out, logged in again after {waits} gate wait(s)"
    if trace.get("signed_in_at_start"):
        return "already signed in: no form, no gate"
    if trace.get("login_form_used"):
        return f"the whole flow; {waits} gate wait(s) before the login was accepted"
    return ""


def _note(scenario: dict, results: dict | None = None) -> str:
    """What happened in a scenario: why it stopped, where a resumed run
    picked up, what the session manager did, and what recovered."""
    last = scenario["last"]
    parts = []
    rerun = last.get("steps_rerun") or []
    if last["status"] != "completed":
        reasons = scenario["failure_reasons"]
        parts.append(reasons[-1] if reasons else last["status"])
    elif last.get("resumed") and rerun:
        parts.append(f"resumed at {rerun[0]}: {len(rerun)} of {len(last['steps'])} "
                     "steps re-run")
    else:
        parts.append(_what_happened(last))
    managed = ((results or {}).get("manager") or {}).get(last.get("profile"))
    if managed:
        parts.append(f"session manager: {managed['health']} ({managed['action']})")
    if scenario["human_interventions"]:
        parts.append(f"{scenario['human_interventions']} human intervention(s)")
    if scenario["recovery"]["needed"]:
        parts.append(f"recovered {scenario['recovery']['recovered']} "
                     f"of {scenario['recovery']['needed']}")
    return "; ".join(part for part in parts if part)


def format_suite(results: dict) -> str:
    """The suite as a table: one line per scenario, then the totals."""
    scenarios = results["scenarios"]
    summary = results["summary"]
    width = max([len(s["scenario"]) for s in scenarios] + [len("scenario")])
    head = (f"  {'scenario':<{width}}  {'tries':>5} {'done':>4}  {'outcome':<9} "
            f"{'time':>8} {'human':>5}  {'steps':<6} what happened")
    lines = [
        f"Acceptance - {results['site']} (a local test site; nothing leaves this machine)",
        f"Trust gate {results['trust_gate_s']:.1f}s, repeat {results['repeat']}. Steps in "
        f"order: {' '.join(STEP_ORDER)}",
        "  marks: s=success  .=not reached  X=failed  B=blocked. tries: a go-and-return "
        "(crash then resume, parked then helped) counts once; time: summed run time",
        "", head, "  " + "-" * (len(head) - 2),
    ]
    for s in scenarios:
        last = s["last"]
        lines.append(
            f"  {s['scenario']:<{width}}  {s['sequences']:>5} {s['sequences_completed']:>4}  "
            f"{s['outcome']:<9} {s['duration_s']['total']:>7.2f}s {s['human_interventions']:>5}  "
            f"{_marks(last):<6} {_note(s, results)}")
    ended = summary["ended"]
    recovery = summary["recovery"]
    lines += [
        "",
        f"Scenarios: {summary['scenario_count']} - ended completed {ended['completed']}, "
        f"failed {ended['failed']}, blocked {ended['blocked']}",
        f"Attempts: {summary['attempts']} ({summary['attempts_completed']} ended completed); "
        f"runs: {summary['runs']} ({summary['runs_completed']} completed), "
        f"{summary['duration_s']['total']}s in total, longest {summary['duration_s']['max']}s",
        f"Recovery: {recovery['needed']} attempts had a run that did not complete; "
        f"{recovery['recovered']} of them ended completed"
        + (f" ({recovery['rate']})" if recovery["rate"] is not None else ""),
        f"Human interventions: {summary['human_interventions']}",
    ]
    return "\n".join(lines)


# -- the crash subprocess ------------------------------------------------------

CRASH_SCRIPT = """
import asyncio, sys
sys.path.insert(0, sys.argv[1])
from app.database import connect
from app.runs import WorkflowRunStore
from browser.acceptance import build_account_workflow, run_account_workflow
from browser.profiles import ProfileStore

async def main():
    with ProfileStore(sys.argv[2]) as store:
        result = await run_account_workflow(
            store, run_store=WorkflowRunStore(connect(sys.argv[3])),
            base_url=sys.argv[4], profile=sys.argv[5],
            username=sys.argv[6], password=sys.argv[7],
            crash_after=sys.argv[8],
            spec_factory=lambda: build_account_workflow(checkpoint=sys.argv[9] == "1"))

asyncio.run(main())
"""

async def crash_in_subprocess(site_url: str, store_root: str, db_path: str, profile: str,
                              username: str, password: str, *, timeout_s: float = 240.0,
                              crash_after: str = "login", checkpoint: bool = False) -> int:
    """Run the workflow in another process and kill it hard, with its
    browser, at the start of the ``crash_after`` step; returns the run id
    it was working on. ``checkpoint`` builds the workflow with the
    checkpoint step (see :func:`build_account_workflow`).

    The engine has already persisted every finished step when the crash
    lands, the profile claim dies with the process, and nothing is
    cleaned up - the resume has to cope with exactly what a real crash
    leaves behind.
    """
    repo_root = str(Path(__file__).resolve().parent.parent)
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-I", "-c", CRASH_SCRIPT, repo_root, store_root, db_path,
        site_url, profile, username, password, crash_after, "1" if checkpoint else "0",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        try:
            line = await asyncio.wait_for(process.stdout.readline(), timeout_s)
        except asyncio.TimeoutError:
            _kill_tree(process.pid)
            raise RuntimeError(f"the crash subprocess never reached the login step "
                               f"within {timeout_s:.0f}s")
        if not line.strip().isdigit():
            _kill_tree(process.pid)
            raise RuntimeError("the crash subprocess died before its run started: "
                               f"{(await process.stderr.read())[:400]!r}")
        _kill_tree(process.pid)
    finally:
        await process.wait()
    return int(line)


def _kill_tree(pid: int) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                       check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        import signal

        subprocess.run(["pkill", "-TERM", "-P", str(pid)], check=False)
        os.kill(pid, signal.SIGKILL)
