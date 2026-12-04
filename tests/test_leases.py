"""Tests for job leases: claims, renewal, reaping, migration, heartbeat."""

import asyncio
import json
import sqlite3
import time

import pytest

from fleet.jobs import JobSpec
from fleet.store import JobStore
from fleet.worker import WorkerPool


@pytest.fixture
def store(tmp_path):
    s = JobStore(str(tmp_path / "fleet.db"))
    yield s
    s.close()


def test_claim_records_lease_and_worker(store):
    store.enqueue(JobSpec(kind="a"))
    job = store.claim_next(worker_id="w-1", lease_s=60)
    assert job is not None
    row = store.get_job(job.id)
    assert row["worker_id"] == "w-1"
    assert row["lease_expires_at"] is not None
    assert row["lease_expires_at"] > time.time()


def test_renew_by_owner_extends(store):
    job_id = store.enqueue(JobSpec(kind="a"))
    job = store.claim_next(worker_id="w-1", lease_s=10)
    assert store.renew_lease(job_id, job.fence, 500) is True
    row = store.get_job(job_id)
    assert row["lease_expires_at"] > time.time() + 400


def test_renew_by_wrong_fence_fails(store):
    job_id = store.enqueue(JobSpec(kind="a"))
    job = store.claim_next(worker_id="w-1", lease_s=10)
    # same-pool reclaim generates a NEW fence: the old token must be refused
    assert store.renew_lease(job_id, "stale-fence-token", 500) is False


def test_renew_non_running_job_fails(store):
    job_id = store.enqueue(JobSpec(kind="a"))
    assert store.renew_lease(job_id, "any-fence", 500) is False  # still queued


def test_reap_expired_requeues_only_expired(store):
    old_id = store.enqueue(JobSpec(kind="a"))
    fresh_id = store.enqueue(JobSpec(kind="b"))
    store.claim_next(worker_id="w-1", lease_s=3600)  # claims 'a'
    store.claim_next(worker_id="w-1", lease_s=3600)  # claims 'b'
    # force 'a' expired
    row = store.get_job(old_id)
    store._conn.execute(
        "UPDATE jobs SET lease_expires_at = ? WHERE id = ?",
        (time.time() - 10, old_id),
    )
    store._conn.commit()
    assert store.reap_expired() == 1
    assert store.get_job(old_id)["status"] == "queued"
    assert store.get_job(fresh_id)["status"] == "running"
    # requeued job is claimable again
    again = store.claim_next(worker_id="w-2")
    assert again is not None and again.id == old_id


def test_mark_done_clears_lease(store):
    job_id = store.enqueue(JobSpec(kind="a"))
    store.claim_next(worker_id="w-1", lease_s=3600)
    store.mark_done(job_id, None)
    row = store.get_job(job_id)
    assert row["status"] == "done"
    assert store.reap_expired() == 0  # done jobs are never reaped


def test_migration_adds_lease_columns_to_old_db(tmp_path):
    # build an OLD-schema database manually
    db_path = str(tmp_path / "old.db")
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE jobs (id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, "
        "payload TEXT, status TEXT, attempts INTEGER, max_attempts INTEGER, "
        "timeout_s REAL, next_attempt_at REAL, last_error TEXT, result TEXT, "
        "created_at REAL, started_at REAL, finished_at REAL)"
    )
    conn.execute(
        "INSERT INTO jobs (kind, payload, status, attempts, max_attempts, "
        "timeout_s, created_at) VALUES ('legacy', '{}', 'queued', 0, 3, 60, 0)"
    )
    conn.commit()
    conn.close()

    store = JobStore(db_path)  # opens + migrates
    assert store.counts()["queued"] == 1
    job = store.claim_next(worker_id="w-9", lease_s=60)
    assert job is not None  # migrated rows are claimable with leases
    store.close()


# -- heartbeat: a slow job with a short lease survives via renewals ---------


def test_slow_job_survives_heartbeat(store):
    async def slow(payload):
        await asyncio.sleep(0.7)
        return "done"

    store.enqueue(JobSpec(kind="slow", payload={}, timeout_s=10, max_attempts=1))
    pool = WorkerPool(
        store,
        handlers={"slow": slow},
        concurrency=1,
        backoff_base_s=0,
        lease_s=0.4,            # expires quickly...
        heartbeat_interval_s=0.15,  # ...but renewals keep it alive
        reap_interval_s=0.2,
    )
    counts = asyncio.run(pool.run_until_idle())
    assert counts["done"] == 1
    assert store.get_job(1)["attempts"] == 1  # never reaped mid-run


def test_reaper_requeues_when_worker_stops_renewing(store):
    async def abandon(payload):
        # stop renewing: simulate worker death by not waiting for completion
        await asyncio.sleep(0.1)
        return "done"

    store.enqueue(JobSpec(kind="x", payload={}, timeout_s=30, max_attempts=1))
    job = store.claim_next(worker_id="ghost", lease_s=0.1)
    assert job is not None
    # ghost worker never renews; reaper should requeue after expiry
    deadline = time.time() + 3
    requeued = False
    while time.time() < deadline:
        if store.reap_expired():
            requeued = True
            break
        time.sleep(0.1)
    assert requeued
    row = store.get_job(job.id)
    assert row["status"] == "queued"


# -- run_forever mode -------------------------------------------------------


def test_run_forever_processes_jobs_and_survives_idle(store):
    async def run():
        pool = WorkerPool(store, handlers={"echo": lambda p: "ok"}, concurrency=1)
        pool_task = asyncio.create_task(pool.run_forever())
        # idle period: no jobs yet - worker must NOT exit
        await asyncio.sleep(0.3)
        store.enqueue(JobSpec(kind="echo"))
        # wait for the job to complete
        for _ in range(50):
            await asyncio.sleep(0.1)
            if store.counts()["done"] == 1:
                break
        await pool.request_stop()
        await pool_task
        return store.counts()

    counts = asyncio.run(run())
    assert counts["done"] == 1


# -- per-claim fencing tokens ------------------------------------------------


def test_same_pool_reclaim_invalidates_old_fence(store):
    """The helper scenario: pool w1 loses a job, another owner completes it,
    lease expires, and the SAME pool reclaims it. The old attempt's
    completion must not overwrite the new claim's result."""
    job_id = store.enqueue(JobSpec(kind="a"))
    old_claim = store.claim_next(worker_id="pool-w1", lease_s=60)
    old_fence = old_claim.fence

    # lease lost -> requeued -> same pool claims it again (new fence)
    assert store.requeue_running() == 1
    new_claim = store.claim_next(worker_id="pool-w1", lease_s=60)
    assert new_claim.fence != old_fence

    # the STALE attempt tries to record its completion with the old fence
    assert store.mark_done(job_id, {"stale": True}, worker_id="pool-w1", fence=old_fence) is False
    assert store.get_job(job_id)["status"] == "running"  # untouched

    # the new fence applies cleanly
    assert store.mark_done(job_id, {"fresh": True}, worker_id="pool-w1", fence=new_claim.fence) is True
    assert json.loads(store.get_job(job_id)["result"]) == {"fresh": True}


# -- environment routing ----------------------------------------------------


def test_env_tagged_job_skipped_by_other_environments(store):
    store.enqueue(JobSpec(kind="a", runs_on="vps"))
    # an empty-env worker must NOT claim it
    assert store.claim_next(worker_id="w-local", lease_s=60, env="local") is None
    assert store.claim_next(worker_id="w-none", lease_s=60, env="") is None
    # a matching worker claims it
    job = store.claim_next(worker_id="w-vps", lease_s=60, env="vps")
    assert job is not None


def test_untagged_job_claimable_by_any_environment(store):
    store.enqueue(JobSpec(kind="a"))
    assert store.claim_next(worker_id="w1", lease_s=60, env="vps") is not None


def test_pool_with_env_processes_tagged_jobs(store):
    async def echo(p):
        return "ok"

    store.enqueue(JobSpec(kind="echo", runs_on="vps"))
    pool = WorkerPool(store, handlers={"echo": echo}, concurrency=1, env="vps")
    counts = asyncio.run(pool.run_until_idle())
    assert counts["done"] == 1


def test_pool_with_wrong_env_leaves_tagged_jobs(store):
    async def echo(p):
        return "ok"

    async def run():
        store.enqueue(JobSpec(kind="echo", runs_on="vps"))
        pool = WorkerPool(store, handlers={"echo": echo}, concurrency=1, env="local")
        pool_task = asyncio.create_task(pool.run_until_idle())
        await asyncio.sleep(1.0)  # pool waits: the job is not for this env
        await pool.request_stop()
        await pool_task
        return store.counts()

    counts = asyncio.run(run())
    assert counts["queued"] == 1  # job untouched
