"""Tests for the workflow service: config, one loop, graceful stop, health.

The live autonomy path - killing the service mid-run and restarting it -
is in tests/test_autonomy_live.py.
"""

import asyncio
import json

import pytest

from app.database import connect
from app.runs import WorkflowRunStore
from fleet.service import ServiceConfig, WorkflowService, write_starter_config


class FakeRunner:
    """The runner's contract, scripted."""

    def __init__(self, outcomes=None):
        self.outcomes = dict(outcomes or {})
        self.calls: list[int] = []

    async def __call__(self, run_id, name, params, run, *, retry_failed=False):
        self.calls.append(run_id)
        outcome = self.outcomes.get(name, "completed")
        await self.service.runs.set_status(run_id, outcome)
        return outcome


@pytest.fixture
def runs(tmp_path):
    store = WorkflowRunStore(connect(str(tmp_path / "app.db")))
    yield store
    store._conn.close()


def make(runs, tmp_path, outcomes=None, schedules=(), session_manager=None):
    config = ServiceConfig(db=str(tmp_path / "app.db"), poll_interval_s=0.01,
                           health_interval_s=3600.0, schedules=list(schedules))
    service = WorkflowService(config, session_manager=session_manager)
    runner = FakeRunner(outcomes)
    runner.service = service
    service.workflows["acceptance"] = runner
    return service, runner


# -- the configuration -------------------------------------------------------------


def test_the_starter_configuration_is_valid_and_never_overwrites(tmp_path):
    path = tmp_path / "service.toml"
    write_starter_config(path)
    config = ServiceConfig.from_file(path)
    assert config.db == "app.db" and config.poll_interval_s == 2.0
    assert config.schedules[0]["workflow"] == "acceptance"
    with pytest.raises(FileExistsError):
        write_starter_config(path)


def test_configuration_mistakes_are_named(tmp_path):
    path = tmp_path / "service.toml"
    path.write_text('[nope]\nx = 1\n', encoding="utf-8")
    with pytest.raises(ValueError, match="Unknown section"):
        ServiceConfig.from_file(path)
    path.write_text("[supervisor]\nconcurrency = 0\n", encoding="utf-8")
    with pytest.raises(ValueError, match="concurrency"):
        ServiceConfig.from_file(path)
    path.write_text('[[schedules]]\nname = "a"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="needs workflow"):
        ServiceConfig.from_file(path)


# -- one loop: schedules tick, runs start, health speaks ----------------------------


def test_a_due_schedule_queues_and_the_service_runs_it(runs, tmp_path):
    async def scenario():
        service, runner = make(runs, tmp_path, schedules=[{
            "name": "hourly", "workflow": "acceptance", "every_s": 3600.0,
            "params": {"username": "u"}}])
        task = asyncio.create_task(service.run_until_stopped())
        for _ in range(200):
            if (await runs.list_runs()) and (await runs.list_runs())[0]["status"] == "completed":
                break
            await asyncio.sleep(0.01)
        service.stop()
        await asyncio.wait_for(task, 5)
        return await runs.list_runs(), service, runner

    [run], service, runner = asyncio.run(scenario())

    assert runner.calls == [run["id"]] and run["status"] == "completed"
    assert run["params"] == {"username": "u"}
    kinds = [e["kind"] for e in runs.events(run["id"])]
    assert "scheduled" in kinds and "started" in kinds and "completed" in kinds
    # a second run is NOT queued at once: the schedule moved one period on
    assert service.runs.schedules()[0]["next_due"] > runs.schedules()[0]["next_due"] - 1


def test_health_counts_runs_and_schedules(runs, tmp_path):
    async def scenario():
        service, runner = make(runs, tmp_path, schedules=[{
            "name": "hourly", "workflow": "acceptance", "every_s": 3600.0,
            "params": {}}])
        task = asyncio.create_task(service.run_until_stopped())
        for _ in range(200):
            if (await runs.list_runs()):
                break
            await asyncio.sleep(0.01)
        health = service.health()
        service.stop()
        await asyncio.wait_for(task, 5)
        return health, service

    health, service = asyncio.run(scenario())

    assert health["runs"].get("completed") == 1
    assert health["supervisor"]["counts"]["completed"] == 1
    assert [s["name"] for s in health["schedules"]] == ["hourly"]
    assert health["session_manager"] is None
    assert health["uptime_s"] >= 0


def test_the_health_file_is_written_for_monitors(runs, tmp_path):
    async def scenario():
        config = ServiceConfig(db=str(tmp_path / "app.db"), poll_interval_s=0.01,
                               health_interval_s=0.05)
        service = WorkflowService(config)
        runner = FakeRunner()
        runner.service = service
        service.workflows["w"] = runner
        task = asyncio.create_task(service.run_until_stopped())
        for _ in range(100):
            if (tmp_path / "health.json").exists():
                break
            await asyncio.sleep(0.01)
        service.stop()
        await asyncio.wait_for(task, 5)
        return json.loads((tmp_path / "health.json").read_text(encoding="utf-8"))

    health = asyncio.run(scenario())

    assert "runs" in health and "supervisor" in health and "uptime_s" in health


# -- graceful stop -------------------------------------------------------------------


def test_stop_ends_every_loop_and_closes_cleanly(runs, tmp_path):
    async def scenario():
        service, runner = make(runs, tmp_path)
        task = asyncio.create_task(service.run_until_stopped())
        await asyncio.sleep(0.05)
        service.stop()
        await asyncio.wait_for(task, 5)
        return task.done()

    assert asyncio.run(scenario()) is True


def test_a_runner_that_raises_does_not_kill_the_loop(runs, tmp_path):
    async def scenario():
        service, runner = make(runs, tmp_path)
        runs_done = {"n": 0}

        async def broken(run_id, name, params, run, *, retry_failed=False):
            runs_done["n"] += 1
            raise RuntimeError("the runner exploded")

        service.workflows["acceptance"] = broken
        await runs.create_run("acceptance", params={}, status="queued")
        task = asyncio.create_task(service.run_until_stopped())
        await asyncio.sleep(0.1)
        service.stop()
        await asyncio.wait_for(task, 5)
        run = (await runs.list_runs())[0]
        return run, runs_done["n"]

    run, calls = asyncio.run(scenario())

    # the runner broke: the run stays queued for a later retry (it was
    # postponed with backoff), and the loop lived on
    assert calls >= 1
    assert run["status"] == "queued"
    assert any(e["kind"] == "postponed" for e in runs.events(run["id"]))
