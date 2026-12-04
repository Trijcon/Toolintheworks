"""Integration test: `python -m fleet worker` processes jobs from a store.

Runs the worker CLI as a subprocess with a local handlers module, enqueues
jobs, and verifies they complete - the same command you'd run on a VPS.
"""

import asyncio
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fleet.jobs import JobSpec
from fleet.store import JobStore

HANDLERS_SPEC = "tests.fixtures_worker:HANDLERS"


@pytest.fixture
def runner_env(tmp_path):
    db_path = str(tmp_path / "fleet.db")
    return {"db": db_path, "handlers": HANDLERS_SPEC}


def start_worker(python: str, db: str, spec: str):
    return subprocess.Popen(
        [python, "-m", "fleet", "worker", "--db", db, "--handlers", spec, "--concurrency", "2"],
        cwd=str(Path(__file__).resolve().parent.parent),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


def wait_for(store: JobStore, status: str, count: int, timeout_s: float = 20.0) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if store.counts().get(status, 0) >= count:
            return True
        time.sleep(0.2)
    return False


def test_worker_cli_processes_jobs(runner_env, tmp_path):
    """A subprocess worker drains enqueued jobs from a shared SQLite store."""
    store = JobStore(runner_env["db"])
    store.enqueue(JobSpec(kind="test.echo", payload={"n": 1}))
    store.enqueue(JobSpec(kind="test.fail_once", payload={"n": 2}, max_attempts=2))
    store.close()

    proc = start_worker(sys.executable, runner_env["db"], runner_env["handlers"])
    try:
        store = JobStore(runner_env["db"])
        assert wait_for(store, "done", 1, timeout_s=30), "echo job did not complete"
        done_job = store.get_job(1)
        assert json.loads(done_job["result"]) == {"echo": {"n": 1}}
        # the failing job exhausted per its retry policy
        deadline = time.time() + 15
        while time.time() < deadline:
            counts = store.counts()
            if counts.get("exhausted", 0) >= 1:
                break
            time.sleep(0.2)
        counts = store.counts()
        assert counts.get("done", 0) == 1
        assert counts.get("exhausted", 0) == 1
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


def test_worker_cli_bad_handler_spec_exits_with_error(runner_env):
    proc = start_worker(sys.executable, runner_env["db"], "no_such_module:HANDLERS")
    try:
        out, _ = proc.communicate(timeout=30)
        assert proc.returncode == 1
        assert "Could not load handlers" in out
    finally:
        if proc.poll() is None:
            proc.kill()


def test_worker_cli_shows_its_startup_banner_and_job_results(runner_env):
    """An idle worker must not look hung: the banner and each finished job
    are printed (they were logged at INFO with logging never configured)."""
    store = JobStore(runner_env["db"])
    store.enqueue(JobSpec(kind="test.echo", payload={"n": 1}))
    store.close()

    proc = start_worker(sys.executable, runner_env["db"], runner_env["handlers"])
    try:
        store = JobStore(runner_env["db"])
        assert wait_for(store, "done", 1, timeout_s=30), "echo job did not complete"
        time.sleep(0.5)                       # let the result line reach stderr
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
    out, _ = proc.communicate()

    assert "Worker starting: 2 handler(s) ['test.echo', 'test.fail_once']" in out
    assert "waiting for jobs" in out
    assert "Job 1 (test.echo) done." in out
