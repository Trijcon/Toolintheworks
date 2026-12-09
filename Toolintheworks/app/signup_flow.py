"""
WIP WIP WIP WIP
Declarative signup workflow: the first WorkflowDefinition.

Steps are pure functions of ``ctx`` (driver, stores, credentials). The
press-and-hold is treated as a BLOCKED state that must be surpassed (WIP)- parked by the engine and
resumed when cleared - NOT a human-in-the-loop architectural dependency.
Everything else runs autonomously with bounded transient retries.
"""

import secrets

from fleet.engine import StepResult, StepSpec, WorkflowSpec

SIGNUP_URL = "https://www.roblox.com/createaccount"


def generate_password() -> str:
    raw = secrets.token_urlsafe(12)
    return raw[:12] + "A7"


def _driver(ctx):
    return ctx["driver"]


def _brief(exc: Exception) -> str:
    """First line of an error: Playwright's messages carry a long call log."""
    return _brief_line(str(exc))


def _brief_line(text: str) -> str:
    lines = text.splitlines()
    return lines[0] if lines else ""


# -- step actions -----------------------------------------------------------


async def step_open_form(ctx) -> StepResult:
    driver = _driver(ctx)
    try:
        await driver.open_signup()
        return StepResult.ok()
    except RuntimeError as exc:
        return StepResult.transient(f"signup page did not load: {exc}")


async def step_birthday(ctx) -> StepResult:
    driver = _driver(ctx)
    birthday = ctx.get("birthday", ("January", "15", "1995"))
    try:
        await driver.set_birthday(*birthday)
        return StepResult.ok()
    except Exception as exc:
        return StepResult.permanent(f"birthday selection failed: {_brief(exc)}")


async def step_username(ctx) -> StepResult:
    driver = _driver(ctx)
    if not await driver.fill_username(ctx["username"]):
        return StepResult.transient("username paste did not land")
    return StepResult.ok()


async def step_password(ctx) -> StepResult:
    driver = _driver(ctx)
    if await driver.fill_password(ctx["password"]):
        return StepResult.ok()
    return StepResult.transient("password paste did not land")


async def step_gender(ctx) -> StepResult:
    await _driver(ctx).pick_gender()
    return StepResult.ok()


async def step_submit(ctx) -> StepResult:
    driver = _driver(ctx)
    if not await driver.submit(dry_run=bool(ctx.get("dry_run"))):
        return StepResult.transient("Sign Up button never enabled")
    return StepResult.ok()


async def step_human_verification(ctx) -> StepResult:
    """Wait for the site's reaction to Sign Up and classify it.

    The click itself proves nothing - the reaction takes seconds to
    render. A press-and-hold modal (HUMAN/PerimeterX) BLOCKS the
    workflow; resuming re-evaluates it. Inline errors fail it
    permanently, and no reaction at all is a transient failure - never a
    success.
    """
    driver = _driver(ctx)
    outcome = ctx["outcome"] = await driver.wait_outcome(ctx.get("outcome_timeout_s", 45.0))
    kind = outcome["outcome"]
    reasons = [_brief_line(error) for error in outcome["errors"]]
    print(f"[signup] after Sign Up: {kind} (url={outcome['url']})"
          + (f" errors={reasons}" if reasons else ""))
    if kind == "challenge":
        return StepResult.blocked(
            "press-and-hold requires human verification in the open browser window"
        )
    if kind == "error":
        return StepResult.permanent("; ".join(outcome["errors"]))
    if kind != "submitted":
        network = outcome.get("network") or []
        posts = [f"POST {entry['status']} {entry['url'][:80]} body={entry['body']}"
                 for entry in network]
        detail = ("network: " + "; ".join(posts)) if posts else             "no POST left the browser"
        return StepResult.transient(
            f"no page reaction after Sign Up ({detail})")
    return StepResult.ok()


async def step_validate(ctx) -> StepResult:
    """Gate before recording: Sign Up must have ended in navigation away
    from the form. An error reaction or a missing one never reaches
    record_account."""
    outcome = ctx.get("outcome")
    if not outcome or outcome["outcome"] != "submitted":
        return StepResult.transient("signup was not confirmed by navigation past the form")
    return StepResult.ok()


async def step_record_account(ctx) -> StepResult:
    """Persist the account record once the form is accepted."""
    stores = ctx["stores"]
    stores["accounts"].create(
        ctx["username"], ctx["password"], status="created"
    )
    stores["registrations"].set_state(ctx["reg_id"], "completed")
    return StepResult.ok()


# -- definition --------------------------------------------------------------


def build_signup_workflow(max_attempts: int = 3, dry_run: bool = False) -> WorkflowSpec:
    """The signup workflow definition (fully autonomous except the PX gate).

    The human_verification step is the ONLY step that can park the
    workflow in BLOCKED - and only because the external service (HUMAN/
    PerimeterX) requires it. If a solver integration becomes available,
    its action replaces this step's action without touching the engine.

    ``dry_run`` stops after the form is filled: Sign Up is never clicked
    and no account is recorded.
    """
    steps = [
        StepSpec(name="open_form", action=step_open_form, max_attempts=max_attempts),
        StepSpec(name="birthday", action=step_birthday, max_attempts=2),
        StepSpec(name="username", action=step_username, max_attempts=max_attempts),
        StepSpec(name="password", action=step_password, max_attempts=max_attempts),
        StepSpec(name="gender", action=step_gender, max_attempts=2),
    ]
    steps.append(StepSpec(name="submit", action=step_submit, max_attempts=max_attempts))
    if not dry_run:
        steps += [
            StepSpec(name="human_verification", action=step_human_verification,
                     max_attempts=max_attempts),
            StepSpec(name="validate", action=step_validate, max_attempts=2),
            StepSpec(name="record_account", action=step_record_account, max_attempts=1),
        ]
    return WorkflowSpec(name="signup", steps=steps)
