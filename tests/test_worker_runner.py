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


# -- Redis backend ------------------------------------------------------------
#
# No Redis server is needed: the subprocess swaps redis.Redis.from_url for an
# in-process fakeredis and then runs the real entry point, so the CLI module
# really is "__main__" - exactly as on a VPS.

REPO_ROOT = Path(__file__).resolve().parent.parent

FAKE_REDIS_WORKER = """
import runpy, sys
import fakeredis, redis

fake = fakeredis.FakeRedis(decode_responses=True)
redis.Redis.from_url = classmethod(lambda cls, *args, **kwargs: fake)
sys.argv = ["fleet", "worker", "--backend", {backend!r}, "--db", {db!r},
            "--handlers", {handlers!r}, "--concurrency", "1"]
runpy.run_module("fleet", run_name="__main__")
"""


def run_until_logged(args: list[str], marker: str, log: Path,
                     timeout_s: float = 60.0) -> tuple[str, int]:
    """Run a process with its output going to ``log``; stop it once ``marker``
    appears (or it exits by itself). Returns (output, exit code)."""
    with open(log, "w", encoding="utf-8") as stream:
        proc = subprocess.Popen(args, cwd=str(REPO_ROOT), stdout=stream,
                                stderr=subprocess.STDOUT)
        try:
            deadline = time.time() + timeout_s
            while proc.poll() is None and time.time() < deadline:
                if marker in log.read_text(encoding="utf-8", errors="replace"):
                    break
                time.sleep(0.2)
        finally:
            if proc.poll() is None:
                proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
    return log.read_text(encoding="utf-8", errors="replace"), proc.returncode


def test_worker_cli_announces_the_queue_without_its_password(tmp_path):
    """`python -m fleet` runs the CLI as "__main__": its logger must still be
    one of the packages shown at INFO, or the queue line is dropped (it was,
    on the first real VPS run). The URL's password must be masked."""
    snippet = FAKE_REDIS_WORKER.format(
        backend="redis://:s3cret-pw@127.0.0.1:6379/0",
        db=str(tmp_path / "unused.db"), handlers=HANDLERS_SPEC)

    out, _ = run_until_logged([sys.executable, "-c", snippet], "Worker starting",
                              tmp_path / "worker.log")

    assert "Connected to queue redis://***@127.0.0.1:6379/0" in out
    assert "Worker starting: 2 handler(s)" in out
    assert "s3cret-pw" not in out


def test_worker_cli_unreachable_redis_exits_1_without_echoing_the_password(tmp_path):
    out, code = run_until_logged(
        [sys.executable, "-m", "fleet", "worker",
         "--backend", "redis://:s3cret-pw@127.0.0.1:1/0",   # nothing listens on port 1
         "--handlers", HANDLERS_SPEC],
        "Could not connect", tmp_path / "worker.log")

    assert code == 1
    assert "Could not connect to Redis" in out
    assert "s3cret-pw" not in out
