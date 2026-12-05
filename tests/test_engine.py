"""Tests for the workflow execution engine (fake steps, fake store)."""

import asyncio

import pytest

from fleet.engine import StepResult, StepSpec, WorkflowEngine, WorkflowSpec


class FakeRunStore:
    """Minimal in-memory store satisfying the engine's protocol."""

    def __init__(self):
        self._runs: dict[int, dict] = {}
        self._next = 1

    async def create_run(self, name: str, ref_id=None, steps: dict | None = None) -> int:
        run_id = self._next
        self._next += 1
        self._runs[run_id] = {
            "id": run_id, "name": name, "ref_id": ref_id,
            "status": "running", "steps": steps or {},
            "current_step": "", "blocked_reason": "",
        }
        return run_id

    async def get_run(self, run_id: int) -> dict | None:
        run = self._runs.get(run_id)
        return dict(run) if run else None

    async def set_steps(self, run_id: int, steps: dict) -> None:
        self._runs[run_id]["steps"] = steps

    async def set_step(self, run_id: int, name: str, status: str,
                       attempts: int, error: str = "") -> None:
        run = self._runs[run_id]
        run["steps"][name] = {"status": status, "attempts": attempts,
                              "error": error, "at": 0.0}
        run["current_step"] = name

    async def set_status(self, run_id: int, status: str, current_step: str = "",
                         blocked_reason: str = "") -> None:
        run = self._runs[run_id]
        run["status"] = status
        run["current_step"] = current_step or run["current_step"]
        run["blocked_reason"] = blocked_reason


def make_engine():
    return WorkflowEngine(FakeRunStore())


def test_successful_workflow_completes():
    calls = []

    async def step_a(ctx):
        calls.append("a")
        return StepResult.ok()

    async def step_b(ctx):
        calls.append("b")
        return StepResult.ok()

    engine = make_engine()
    run_id = asyncio.run(engine.store.create_run("wf"))
    spec = WorkflowSpec(name="wf", steps=[
        StepSpec(name="a", action=step_a),
        StepSpec(name="b", action=step_b),
    ])
    status = asyncio.run(engine.execute(run_id, spec, {}))
    assert status == "completed"
    assert calls == ["a", "b"]
    run = asyncio.run(engine.store.get_run(run_id))
    assert run["status"] == "completed"
    assert run["steps"]["a"]["status"] == "success"


def test_transient_failure_retries_then_succeeds():
    calls = {"n": 0}

    async def flaky(ctx):
        calls["n"] += 1
        if calls["n"] < 3:
            return StepResult.transient("network blip")
        return StepResult.ok()

    engine = make_engine()
    run_id = asyncio.run(engine.store.create_run("wf"))
    spec = WorkflowSpec(name="wf", steps=[
        StepSpec(name="flaky", action=flaky, max_attempts=5, backoff_s=0),
    ])
    status = asyncio.run(engine.execute(run_id, spec, {}))
    assert status == "completed"
    assert calls["n"] == 3
    run = asyncio.run(engine.store.get_run(run_id))
    assert run["steps"]["flaky"]["attempts"] == 3


def test_transient_exhaustion_fails_workflow():
    async def always_transient(ctx):
        return StepResult.transient("down")

    engine = make_engine()
    run_id = asyncio.run(engine.store.create_run("wf"))
    spec = WorkflowSpec(name="wf", steps=[
        StepSpec(name="t", action=always_transient, max_attempts=2, backoff_s=0),
    ])
    status = asyncio.run(engine.execute(run_id, spec, {}))
    assert status == "failed"
    run = asyncio.run(engine.store.get_run(run_id))
    assert run["steps"]["t"]["status"] == "failed"


def test_permanent_failure_fails_immediately():
    calls = {"n": 0}

    async def permanent(ctx):
        calls["n"] += 1
        return StepResult.permanent("username taken")

    engine = make_engine()
    run_id = asyncio.run(engine.store.create_run("wf"))
    spec = WorkflowSpec(name="wf", steps=[
        StepSpec(name="p", action=permanent, max_attempts=5, backoff_s=0),
    ])
    status = asyncio.run(engine.execute(run_id, spec, {}))
    assert status == "failed"
    assert calls["n"] == 1  # no retries for permanent failures


def test_exception_in_step_is_transient():
    async def raising(ctx):
        raise RuntimeError("boom")

    engine = make_engine()
    run_id = asyncio.run(engine.store.create_run("wf"))
    spec = WorkflowSpec(name="wf", steps=[
        StepSpec(name="r", action=raising, max_attempts=1, backoff_s=0),
    ])
    status = asyncio.run(engine.execute(run_id, spec, {}))
    assert status == "failed"
    run = asyncio.run(engine.store.get_run(run_id))
    assert "boom" in run["steps"]["r"]["error"]


def test_blocked_parks_the_workflow():
    async def gate(ctx):
        return StepResult.blocked("human verification required")

    engine = make_engine()
    run_id = asyncio.run(engine.store.create_run("wf"))
    spec = WorkflowSpec(name="wf", steps=[
        StepSpec(name="gate", action=gate),
    ])
    status = asyncio.run(engine.execute(run_id, spec, {}))
    assert status == "blocked"
    run = asyncio.run(engine.store.get_run(run_id))
    assert run["status"] == "blocked"
    assert run["steps"]["gate"]["status"] == "blocked"


def test_resume_clears_blocked_and_continues():
    async def gate(ctx):
        return StepResult.blocked("waiting")

    async def finish(ctx):
        return StepResult.ok()

    engine = make_engine()
    run_id = asyncio.run(engine.store.create_run("wf"))
    spec = WorkflowSpec(name="wf", steps=[
        StepSpec(name="gate", action=gate),
        StepSpec(name="finish", action=finish),
    ])
    status = asyncio.run(engine.execute(run_id, spec, {}))
    assert status == "blocked"

    # resume: the gate re-evaluates fresh (cleared) and the flow continues
    async def cleared(ctx):
        return StepResult.ok()

    spec.steps[0].action = cleared
    status = asyncio.run(engine.execute(run_id, spec, {}))
    assert status == "completed"
    run = asyncio.run(engine.store.get_run(run_id))
    # blocked attempts were reset on resume
    assert run["steps"]["gate"]["attempts"] == 1


def test_resume_skips_successful_steps():
    calls = []

    async def done_step(ctx):
        calls.append("done")
        return StepResult.ok()

    engine = make_engine()
    run_id = asyncio.run(engine.store.create_run("wf"))
    spec = WorkflowSpec(name="wf", steps=[StepSpec(name="done", action=done_step)])
    asyncio.run(engine.execute(run_id, spec, {}))

    async def should_not_run(ctx):
        calls.append("SHOULD-NOT-RUN")
        return StepResult.ok()

    spec.steps.append(StepSpec(name="extra", action=should_not_run))
    status = asyncio.run(engine.execute(run_id, spec, {}))
    assert status == "completed"
    # the successful step was skipped; only the new step executed
    assert calls == ["done", "SHOULD-NOT-RUN"]


def test_steps_run_in_order(ctx_store=None):
    order = []

    async def s1(ctx):
        order.append(1)
        return StepResult.ok()

    async def s2(ctx):
        order.append(2)
        return StepResult.ok()

    engine = make_engine()
    run_id = asyncio.run(engine.store.create_run("wf"))
    spec = WorkflowSpec(name="wf", steps=[
        StepSpec(name="one", action=s1),
        StepSpec(name="two", action=s2),
    ])
    asyncio.run(engine.execute(run_id, spec, {}))
    assert order == [1, 2]


def test_ctx_is_shared_between_steps():
    seen = {}

    async def writer(ctx):
        ctx["value"] = 42
        return StepResult.ok()

    async def reader(ctx):
        seen["value"] = ctx.get("value")
        return StepResult.ok()

    engine = make_engine()
    run_id = asyncio.run(engine.store.create_run("wf"))
    spec = WorkflowSpec(name="wf", steps=[
        StepSpec(name="writer", action=writer),
        StepSpec(name="reader", action=reader),
    ])
    asyncio.run(engine.execute(run_id, spec, {}))
    assert seen["value"] == 42


def test_engine_logs_each_step_so_a_long_run_is_observable(caplog):
    """Steps can take a minute each (page loads, captcha waits): the engine
    reports start and result at INFO, not only retries at WARNING."""
    import logging

    async def step(ctx):
        return StepResult.ok()

    async def blocked_step(ctx):
        return StepResult.blocked("press-and-hold required")

    engine = make_engine()
    run_id = asyncio.run(engine.store.create_run("wf"))
    spec = WorkflowSpec(name="wf", steps=[
        StepSpec(name="open_form", action=step),
        StepSpec(name="hold", action=blocked_step),
    ])
    with caplog.at_level(logging.INFO, logger="fleet.engine"):
        status = asyncio.run(engine.execute(run_id, spec, {}))

    assert status == "blocked"
    assert "Step open_form: running (attempt 1)" in caplog.text
    assert "Step open_form: ok" in caplog.text
    assert "Step hold: blocked (press-and-hold required)" in caplog.text


def test_step_result_fields_are_plain_values():
    """A field that shares its name with a classmethod gets that bound
    method as its default - truthy on EVERY instance. Keep them apart."""
    import dataclasses

    results = [StepResult.ok(), StepResult.transient("t"),
               StepResult.permanent("p"), StepResult.blocked("b")]

    for result in results:
        for spec in dataclasses.fields(StepResult):
            assert type(getattr(result, spec.name)) in (bool, str), spec.name
    assert [r.succeeded for r in results] == [True, False, False, False]
    assert dataclasses.asdict(StepResult.ok()) == {
        "succeeded": True, "error": "", "is_permanent": False,
        "is_blocked": False, "blocked_reason": ""}


# -- what a parked or failed run says and where it resumes ----------------------


def test_a_blocked_run_carries_the_steps_own_reason():
    async def gate(ctx):
        return StepResult.blocked("waiting for the payout to clear")

    engine = make_engine()
    run_id = asyncio.run(engine.store.create_run("wf"))
    spec = WorkflowSpec(name="wf", steps=[StepSpec(name="gate", action=gate)])

    assert asyncio.run(engine.execute(run_id, spec, {})) == "blocked"
    run = asyncio.run(engine.store.get_run(run_id))
    assert run["blocked_reason"] == "waiting for the payout to clear"
    assert run["current_step"] == "gate"


def test_a_failed_run_stays_failed_until_resumed_at_its_failed_step():
    calls = []
    broken = True

    async def first(ctx):
        calls.append("first")
        return StepResult.ok()

    async def flaky(ctx):
        calls.append("flaky")
        return StepResult.transient("site down") if broken else StepResult.ok()

    async def last(ctx):
        calls.append("last")
        return StepResult.ok()

    engine = make_engine()
    run_id = asyncio.run(engine.store.create_run("wf"))
    spec = WorkflowSpec(name="wf", steps=[
        StepSpec(name="first", action=first),
        StepSpec(name="flaky", action=flaky, max_attempts=2, backoff_s=0),
        StepSpec(name="last", action=last),
    ])
    assert asyncio.run(engine.execute(run_id, spec, {})) == "failed"
    assert calls == ["first", "flaky", "flaky"]

    # a failure is a decision to stop: resuming does not un-fail it by default
    broken = False
    assert asyncio.run(engine.execute(run_id, spec, {})) == "failed"
    assert calls == ["first", "flaky", "flaky"]

    # asked to retry, the run resumes at the failed step; the success
    # before it is kept and not done again
    assert asyncio.run(engine.execute(run_id, spec, {}, retry_failed=True)) == "completed"
    assert calls == ["first", "flaky", "flaky", "flaky", "last"]
    run = asyncio.run(engine.store.get_run(run_id))
    assert run["steps"]["first"]["attempts"] == 1 and run["steps"]["flaky"]["attempts"] == 1
