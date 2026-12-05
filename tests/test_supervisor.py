"""Tests for the recovery supervisor: what goes on without a person.

A fake engine stands in for the real one - it writes the run's status the
way the engine does (its contract) and returns a scripted outcome - so the
tests drive the supervisor's decisions: who is taken up, who is resumed,
who is left parked. The engine's own rules are tested in test_engine.py;
supervisor and engine together are exercised on real browsers in
tests/test_autonomy_live.py.
"""

import asyncio
import time

import pytest

from app.database import connect
from app.runs import WorkflowRunStore
from fleet.supervisor import EVENTS, RecoverySupervisor


class FakeEngine:
    """The engine's contract with a scripted outcome per run.

    An outcome is ``"completed"`` / ``"failed"`` / ``"blocked"`` (or a
    ``(status, kind)`` pair). Failed and blocked outcomes write the step
    that produced them, the way the real engine records it - the
    supervisor reads the step's ``kind`` to decide what may be resumed.
    """

    def __init__(self, runs, outcomes=None):
        self.runs = runs
        # a value is one outcome, or a list consumed in order (the last
        # sticks): fail once then succeed, or fail for as long as needed
        self.outcomes = {k: (list(v) if isinstance(v, list) else [v])
                         for k, v in dict(outcomes or {}).items()}
        self.executed: list[int] = []
        self.retried: list[tuple[int, bool]] = []

    async def execute(self, run_id, spec, ctx, *, retry_failed=False):
        self.executed.append(run_id)
        self.retried.append((run_id, retry_failed))
        script = self.outcomes.get(run_id, ["completed"])
        outcome = script.pop(0) if len(script) > 1 else script[0]
        status, kind = outcome if isinstance(outcome, tuple) else (outcome, None)
        if status in ("failed", "blocked"):
            await self.runs.set_steps(run_id, {"the_step": {
                "status": status, "attempts": 1, "error": "scripted",
                "kind": kind or ("human" if status == "blocked" else "transient"),
                "at": 0.0}})
        await self.runs.set_status(run_id, status)
        return status


@pytest.fixture
def runs(tmp_path):
    store = WorkflowRunStore(connect(str(tmp_path / "app.db")))
    yield store
    store._conn.close()


class Clock:
    def __init__(self):
        self.t = time.time()

    def now(self):
        return self.t

    def advance(self, s):
        self.t += s


def make(runs, outcomes=None, **kwargs):
    clock = kwargs.pop("clock", None) or Clock()
    kwargs.setdefault("executor_id", "sup-1")
    engine = FakeEngine(runs, outcomes)
    supervisor = RecoverySupervisor(
        runs, workflows={"wf": lambda params, run: None}, now=clock.now, **kwargs)
    supervisor.engine = engine
    return supervisor, engine, clock


def zero():
    return {k: 0 for k in EVENTS}


async def start_pass(supervisor, engine):
    """One pass over one queued run; returns (did, run)."""
    [run] = [r for r in await supervisor.runs.list_runs() if r["name"] == "wf"]
    did = await supervisor.pass_once()
    return did, await supervisor.runs.get_run(run["id"])


def run_pass(runs, outcomes=None, **kwargs):
    """A pass over a fresh queued run, from sync tests.

    Returns (run_id, did, final run, supervisor, engine).
    """

    async def scenario():
        run_id = await runs.create_run("wf", params={}, status="queued")
        supervisor, engine, _ = make(runs, outcomes, **kwargs)
        did = await supervisor.pass_once()
        return run_id, did, await runs.get_run(run_id), supervisor, engine

    return asyncio.run(scenario())


# -- taking up queued runs -------------------------------------------------------


def test_a_queued_run_is_started_and_completed(runs):
    run_id, did, run, supervisor, engine = run_pass(runs)

    # a pass counts what it did to the run, verdict included
    assert did == {**zero(), "started": 1, "completed": 1}
    assert engine.executed == [run_id] and engine.retried == [(run_id, False)]
    assert run["status"] == "completed"       # the engine's verdict, in the run
    assert [e["kind"] for e in runs.events(run_id)] == ["started", "completed"]
    assert supervisor.snapshot()["counts"]["started"] == 1


def test_a_run_whose_workflow_has_no_factory_is_left_alone(runs):
    async def scenario():
        run_id = await runs.create_run("unknown-thing", status="queued")
        supervisor, engine, _ = make(runs)
        did = await supervisor.pass_once()
        return run_id, did, await runs.get_run(run_id), supervisor.counts, engine

    run_id, did, run, counts, engine = asyncio.run(scenario())

    assert did == zero()
    assert engine.executed == [] and run["status"] == "queued"
    assert counts["started"] == 0


# -- failed runs: transient resumes with backoff, permanent stays ----------------


def test_a_transient_failure_is_resumed_once_its_backoff_has_passed(runs):
    async def scenario():
        run_id = await runs.create_run("wf", params={}, status="queued")
        supervisor, engine, clock = make(runs, {run_id: ["failed", "completed"]},
                                         backoff_base_s=10.0)
        await supervisor.pass_once()                   # executes, fails transiently
        after = await runs.get_run(run_id)
        soon = await supervisor.pass_once()            # the backoff has not passed
        done_by_soon = list(engine.executed)
        clock.advance(11.0)
        later = await supervisor.pass_once()           # resumed
        return (run_id, after, soon, done_by_soon, later, await runs.get_run(run_id),
                engine, supervisor)

    (run_id, after, soon, done_by_soon, later, final, engine,
     supervisor) = asyncio.run(scenario())

    # the first execution is a start: "resumes" counts from the first resume
    assert after["status"] == "failed" and after["resumes"] == 0
    assert soon["resumed"] == 0 and done_by_soon == [run_id]       # waited out
    assert later["resumed"] == 1 and engine.executed == [run_id] * 2
    assert engine.retried[-1] == (run_id, True)                     # resumed, not started
    assert final["status"] == "completed"
    kinds = [e["kind"] for e in runs.events(run_id)]
    assert kinds == ["started", "postponed", "resumed", "completed"]
    assert supervisor.snapshot()["counts"]["resumed"] == 1


def test_a_permanent_failure_is_left_for_good(runs):
    async def scenario():
        run_id = await runs.create_run("wf", params={}, status="queued")
        await runs.set_steps(run_id, {
            "verify": {"status": "failed", "attempts": 1, "error": "wrong password",
                       "kind": "permanent", "at": 0.0}})
        supervisor, engine, clock = make(runs, {run_id: ("failed", "permanent")})
        first = await supervisor.pass_once()
        clock.advance(3600)
        second = await supervisor.pass_once()
        return (run_id, first, second, await runs.get_run(run_id), engine,
                supervisor.counts)

    (run_id, first, second, run, engine, counts) = asyncio.run(scenario())

    # executed once (to learn the kind from its own verdict), then left
    assert engine.executed == [run_id]
    assert first["exhausted"] == 1 and first["resumed"] == 0
    assert second == zero()
    assert run["status"] == "failed"
    assert "permanent" in runs.events(run_id)[-1]["detail"]
    assert counts["exhausted"] == 1


def test_a_failed_run_without_steps_is_not_the_supervisors_to_guess_at(runs):
    async def scenario():
        run_id = await runs.create_run("wf", params={}, status="failed")
        supervisor, engine, _ = make(runs)
        did = await supervisor.pass_once()
        return did, await runs.get_run(run_id), engine

    did, run, engine = asyncio.run(scenario())

    assert did["resumed"] == 0 and engine.executed == []
    assert run["status"] == "failed"


# -- the resume limit ------------------------------------------------------------


def test_resumes_stop_at_the_limit_and_the_run_is_left_for_a_person(runs):
    async def scenario():
        run_id = await runs.create_run("wf", params={}, status="queued")
        supervisor, engine, clock = make(runs, {run_id: ["failed", "failed"]},
                                         backoff_base_s=0.0, max_resumes=2)
        resumes = []
        for _ in range(8):
            await supervisor.pass_once()
            resumes.append((await runs.get_run(run_id))["resumes"])
            clock.advance(1.0)
        return (await runs.get_run(run_id), resumes, runs.events(run_id),
                supervisor.counts)

    final, resumes, events, counts = asyncio.run(scenario())

    # start, resume, resume - then the limit is hit and nothing runs again
    assert resumes == [0, 1, 2, 2, 2, 2, 2, 2]
    assert final["status"] == "failed" and final["resumes"] == 2
    kinds = [e["kind"] for e in events]
    assert kinds.count("exhausted") == 1 and kinds.count("resumed") == 2
    assert counts["exhausted"] == 1


# -- parked runs ------------------------------------------------------------------


def test_a_blocked_run_is_parked_named_once_and_never_touched(runs):
    async def scenario():
        run_id = await runs.create_run("wf", params={}, status="queued")
        await runs.set_status(run_id, "blocked", blocked_reason="one-time code")
        supervisor, engine, _ = make(runs)
        first = await supervisor.pass_once()
        second = await supervisor.pass_once()
        return (run_id, first, second, await runs.get_run(run_id), engine,
                runs.events(run_id))

    (run_id, first, second, run, engine, events) = asyncio.run(scenario())

    assert engine.executed == []
    assert run["status"] == "blocked"                 # the supervisor never touches it
    assert first["parked"] == 1 and second["parked"] == 0     # named once
    assert any(e["kind"] == "parked" and "one-time code" in e["detail"] for e in events)


# -- leases: one executor per run -------------------------------------------------


def test_a_run_with_a_live_lease_is_left_alone(runs):
    async def scenario():
        run_id = await runs.create_run("wf", params={}, status="queued")
        await runs.claim_run(run_id, "another-worker", stale_after_s=120.0)
        supervisor, engine, _ = make(runs, lease_s=120.0)
        did = await supervisor.pass_once()
        return run_id, did, await runs.get_run(run_id), engine

    run_id, did, run, engine = asyncio.run(scenario())

    assert did == zero()
    assert engine.executed == [] and run["owner"] == "another-worker"


def test_a_stale_lease_is_taken_over(runs):
    async def scenario():
        clock = Clock()
        run_id = await runs.create_run("wf", params={}, status="queued")
        await runs.claim_run(run_id, "dead-worker", stale_after_s=120.0, now=clock.now())
        await runs.set_status(run_id, "running")
        clock.advance(121.0)                           # its executor died
        supervisor, engine, _ = make(runs, clock=clock, lease_s=120.0)
        did = await supervisor.pass_once()
        return run_id, did, await runs.get_run(run_id), engine

    run_id, did, run, engine = asyncio.run(scenario())

    assert did["requeued"] == 1 and did["completed"] == 1   # taken over and driven home
    assert engine.executed == [run_id] and engine.retried == [(run_id, True)]
    assert run["status"] == "completed" and run["owner"] == "sup-1"
    assert any(e["kind"] == "requeued" for e in runs.events(run_id))


def test_of_two_supervisors_exactly_one_takes_a_run(runs):
    async def scenario():
        run_id = await runs.create_run("wf", params={}, status="queued")
        supervisor_a, engine_a, _ = make(runs, executor_id="sup-a")
        supervisor_b, engine_b, _ = make(runs, executor_id="sup-b")
        first = await supervisor_a.consider(await runs.get_run(run_id))
        second = await supervisor_b.consider(await runs.get_run(run_id))
        return first, second, engine_a.executed, engine_b.executed

    first, second, a_executed, b_executed = asyncio.run(scenario())

    assert first == ["started", "completed"] and second == []
    assert a_executed and not b_executed               # the run ran once, not twice


# -- the loop ---------------------------------------------------------------------


def test_the_loop_runs_passes_until_stopped(runs):
    async def scenario():
        run_id = await runs.create_run("wf", params={}, status="queued")
        supervisor, engine, _ = make(runs, poll_interval_s=0.01)
        task = supervisor.start()
        for _ in range(300):
            if (await runs.get_run(run_id))["status"] == "completed":
                break
            await asyncio.sleep(0.01)
        supervisor.stop()
        await asyncio.wait_for(task, 5)
        return (await runs.get_run(run_id))["status"], supervisor.snapshot()

    status, snap = asyncio.run(scenario())

    assert status == "completed"
    assert snap["counts"]["completed"] >= 1 and snap["executor"] == "sup-1"
    assert snap["active"] == []


def test_a_pass_that_raises_does_not_kill_the_loop(runs):
    async def scenario():
        supervisor, engine, _ = make(runs, poll_interval_s=0.01)
        looks = {"n": 0}

        async def broken_pass():
            looks["n"] += 1
            if looks["n"] == 1:
                raise RuntimeError("the first look explodes")
            return zero()

        supervisor.pass_once = broken_pass
        task = supervisor.start()
        await asyncio.sleep(0.2)
        supervisor.stop()
        await asyncio.wait_for(task, 5)
        return looks["n"]

    looks = asyncio.run(scenario())

    assert looks >= 2                                  # it came back after the crash
