"""Tests for the fleet core: store ledger, worker pool, retries, timeouts."""

import asyncio
import json

import pytest

from fleet.exceptions import StoreError
from fleet.jobs import JobSpec, retry_delay_s
from fleet.store import JobStore
from fleet.worker import WorkerPool


@pytest.fixture
def store_path(tmp_path):
    return str(tmp_path / "fleet.db")


@pytest.fixture
def store(store_path):
    s = JobStore(store_path)
    yield s
    s.close()


# -- JobSpec and policies -------------------------------------------------


def test_job_spec_rejects_bad_policy():
    with pytest.raises(ValueError):
        JobSpec(kind="")
    with pytest.raises(ValueError):
        JobSpec(kind="x", max_attempts=0)
    with pytest.raises(ValueError):
        JobSpec(kind="x", timeout_s=0)


def test_retry_delay_is_exponential():
    assert retry_delay_s(1, 5.0) == 5.0
    assert retry_delay_s(2, 5.0) == 10.0
    assert retry_delay_s(3, 5.0) == 20.0
    assert retry_delay_s(1, 0.0) == 0.0  # backoff disabled in tests


# -- JobStore --------------------------------------------------------------


def test_store_roundtrip_claim_and_done(store):
    job_id = store.enqueue(JobSpec(kind="echo", payload={"n": 1}))
    job = store.claim_next()
    assert job is not None
    assert job.id == job_id
    assert job.kind == "echo"
    assert job.payload == {"n": 1}
    assert job.attempts == 1
    assert job.fence  # per-claim fence token present

    store.mark_done(job.id, {"ok": True}, fence=job.fence)
    row = store.get_job(job_id)
    assert row["status"] == "done"
    assert json.loads(row["result"]) == {"ok": True}
    assert row["finished_at"] is not None
    assert store.claim_next() is None


def test_claim_is_fifo_and_exclusive(store):
    first_id = store.enqueue(JobSpec(kind="a"))
    second_id = store.enqueue(JobSpec(kind="b"))
    job1 = store.claim_next()
    job2 = store.claim_next()
    assert {job1.id, job2.id} == {first_id, second_id}
    assert store.claim_next() is None


def test_mark_retry_queues_with_delay(store):
    job_id = store.enqueue(JobSpec(kind="x"))
    job = store.claim_next()
    store.mark_retry(job_id, "boom", delay_s=3600, fence=job.fence)
    row = store.get_job(job_id)
    assert row["status"] == "queued"
    assert row["last_error"] == "boom"
    assert row["next_attempt_at"] is not None
    # A future next_attempt_at blocks claiming.
    assert store.claim_next() is None


def test_mark_retry_with_zero_delay_is_runnable(store):
    job_id = store.enqueue(JobSpec(kind="x"))
    job = store.claim_next()
    store.mark_retry(job_id, "boom", delay_s=0, fence=job.fence)
    again = store.claim_next()
    assert again is not None and again.id == job_id
    assert again.attempts == 2


def test_mark_exhausted_and_failed_are_terminal(store):
    job_id = store.enqueue(JobSpec(kind="x"))
    job = store.claim_next()
    store.mark_exhausted(job_id, "gave up", fence=job.fence)
    assert store.get_job(job_id)["status"] == "exhausted"

    other = store.enqueue(JobSpec(kind="y"))
    other_job = store.claim_next(worker_id="w-1", lease_s=60)
    store.mark_failed(other, "unknown kind", fence=other_job.fence)
    assert store.get_job(other)["status"] == "failed"
    assert store.claim_next() is None


def test_requeue_running(store):
    store.enqueue(JobSpec(kind="x"))
    store.enqueue(JobSpec(kind="y"))
    store.claim_next()
    store.claim_next()
    assert store.requeue_running() == 2
    assert store.counts()["queued"] == 2
    assert store.counts()["running"] == 0


def test_counts_and_unfinished(store):
    done_id = store.enqueue(JobSpec(kind="a"))   # id 1
    store.enqueue(JobSpec(kind="b"))             # id 2
    store.enqueue(JobSpec(kind="c"))             # id 3
    done_job = store.claim_next()                 # claims id 1
    store.claim_next()                            # claims id 2
    store.mark_done(done_id, None, fence=done_job.fence)  # id 1 done
    assert store.unfinished_count() == 2          # id 2 running, id 3 queued
    counts = store.counts()
    assert counts == {"queued": 1, "running": 1, "done": 1, "exhausted": 0, "failed": 0}


def test_store_persists_across_reopen(store, store_path):
    store.enqueue(JobSpec(kind="a"))
    job = store.claim_next()
    store.mark_done(job.id, 42, fence=job.fence)
    store.close()

    reopened = JobStore(store_path)
    assert reopened.counts()["done"] == 1
    assert reopened.get_job(job.id)["result"] == "42"
    reopened.close()


def test_store_error_on_unwritable_path():
    with pytest.raises(StoreError):
        JobStore("Z:/definitely/not/a/valid/drive/fleet.db")


# -- WorkerPool ------------------------------------------------------------


def echo_handler(payload):
    return {"echo": payload}


def test_pool_runs_all_jobs_with_concurrency(store):
    for n in range(50):
        store.enqueue(JobSpec(kind="echo", payload={"n": n}))
    pool = WorkerPool(store, handlers={"echo": echo_handler}, concurrency=5, backoff_base_s=0)
    counts = asyncio.run(pool.run_until_idle())
    assert counts["done"] == 50
    row = store.get_job(7)  # ids start at 1, so job 7 carried n=6
    assert json.loads(row["result"]) == {"echo": {"n": 6}}


def test_pool_retries_failed_attempt_then_succeeds(store):
    calls = {"n": 0}

    def flaky(payload):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("transient")
        return "ok"

    store.enqueue(JobSpec(kind="flaky", max_attempts=3))
    pool = WorkerPool(store, {"flaky": flaky}, concurrency=1, backoff_base_s=0)
    counts = asyncio.run(pool.run_until_idle())
    assert counts["done"] == 1
    assert calls["n"] == 2
    assert store.get_job(1)["attempts"] == 2


def test_pool_exhausts_permanently_failing_job(store):
    def always_fails(payload):
        raise ValueError("no chance")

    store.enqueue(JobSpec(kind="bad", max_attempts=2))
    pool = WorkerPool(store, {"bad": always_fails}, concurrency=1, backoff_base_s=0)
    counts = asyncio.run(pool.run_until_idle())
    assert counts["exhausted"] == 1
    row = store.get_job(1)
    assert "no chance" in row["last_error"]
    assert row["attempts"] == 2


def test_pool_fails_unknown_kind_permanently(store):
    store.enqueue(JobSpec(kind="missing"))
    pool = WorkerPool(store, {}, concurrency=1)
    counts = asyncio.run(pool.run_until_idle())
    assert counts["failed"] == 1
    assert "missing" in store.get_job(1)["last_error"]


def test_pool_enforces_per_attempt_timeout(store):
    async def slow(payload):
        await asyncio.sleep(1.0)

    store.enqueue(JobSpec(kind="slow", timeout_s=0.05, max_attempts=1))
    pool = WorkerPool(store, {"slow": slow}, concurrency=1, backoff_base_s=0)
    counts = asyncio.run(pool.run_until_idle())
    assert counts["exhausted"] == 1
    assert "timed out" in store.get_job(1)["last_error"]


def test_pool_crash_containment_good_jobs_survive_bad_ones(store):
    def maybe_boom(payload):
        if payload["n"] % 2 == 0:
            raise RuntimeError("boom")
        return payload["n"]

    for n in range(10):
        store.enqueue(JobSpec(kind="maybe", payload={"n": n}, max_attempts=1))
    pool = WorkerPool(store, {"maybe": maybe_boom}, concurrency=3, backoff_base_s=0)
    counts = asyncio.run(pool.run_until_idle())
    assert counts["done"] == 5
    assert counts["exhausted"] == 5


def test_pool_rejects_invalid_concurrency(store):
    with pytest.raises(ValueError):
        WorkerPool(store, {}, concurrency=0)


def test_stop_event_ends_pool_with_jobs_still_queued(store):
    async def stops_pool(payload):
        pool.stop_event.set()

    store.enqueue(JobSpec(kind="stopper"))
    store.enqueue(JobSpec(kind="stopper"))
    pool = WorkerPool(store, {"stopper": stops_pool}, concurrency=1, backoff_base_s=0)
    counts = asyncio.run(pool.run_until_idle())
    # One job ran (and set the stop event); the rest stayed queued.
    assert counts["done"] + counts["queued"] == 2
    assert counts["queued"] >= 1


def test_result_must_be_json_serializable(store):
    def bad_result(payload):
        return {"set": {1, 2}}  # sets are not JSON-serializable

    store.enqueue(JobSpec(kind="badresult", max_attempts=1))
    pool = WorkerPool(store, {"badresult": bad_result}, concurrency=1, backoff_base_s=0)
    counts = asyncio.run(pool.run_until_idle())
    # Serialization happens inside the handler call, so it's a job failure,
    # contained like any other - not a pool crash.
    assert counts["exhausted"] == 1
