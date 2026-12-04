"""Tests for lease fencing: stale workers cannot clobber live results."""

import asyncio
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


def test_stale_done_is_refused(store):
    job_id = store.enqueue(JobSpec(kind="a"))
    store.claim_next(worker_id="w1", lease_s=60)
    # another worker reclaimed the job mid-run
    store._conn.execute("UPDATE jobs SET worker_id = 'thief' WHERE id = ?", (job_id,))
    store._conn.commit()

    assert store.mark_done(job_id, {"stale": True}, worker_id="w1") is False
    row = store.get_job(job_id)
    assert row["status"] == "running"
    assert row["worker_id"] == "thief"


def test_owner_done_is_applied(store):
    job_id = store.enqueue(JobSpec(kind="a"))
    store.claim_next(worker_id="w1", lease_s=60)
    assert store.mark_done(job_id, {"ok": True}, worker_id="w1") is True
    assert store.get_job(job_id)["status"] == "done"


def test_stale_retry_is_refused(store):
    job_id = store.enqueue(JobSpec(kind="a"))
    store.claim_next(worker_id="w1", lease_s=60)
    store._conn.execute("UPDATE jobs SET worker_id = 'thief' WHERE id = ?", (job_id,))
    store._conn.commit()

    assert store.mark_retry(job_id, "boom", delay_s=0, worker_id="w1") is False
    assert store.get_job(job_id)["status"] == "running"  # not requeued by stale


def test_stale_exhausted_and_failed_refused(store):
    job_id = store.enqueue(JobSpec(kind="a"))
    store.claim_next(worker_id="w1", lease_s=60)
    store.mark_exhausted(job_id, "nope", worker_id="thief")
    assert store.get_job(job_id)["status"] == "running"

    other = store.enqueue(JobSpec(kind="b"))
    store.claim_next(worker_id="w1", lease_s=60)
    store.mark_failed(other, "nope", worker_id="thief")
    assert store.get_job(other)["status"] == "running"


def test_pool_discards_completion_after_lease_theft(store):
    """Slow handler + stolen job: the stale pool must NOT record 'done'."""
    steal_at = {"t": 0.3}

    async def slow(payload):
        await asyncio.sleep(0.8)
        return "late result"

    store.enqueue(JobSpec(kind="slow", payload={}, timeout_s=10, max_attempts=1))

    async def run():
        pool = WorkerPool(
            store,
            handlers={"slow": slow},
            concurrency=1,
            lease_s=0.3,
            heartbeat_interval_s=0.15,
            reap_interval_s=5.0,
            backoff_base_s=0,
        )
        pool_task = asyncio.create_task(pool.run_forever())
        await asyncio.sleep(steal_at["t"])  # mid-run: thief takes the job
        store._conn.execute(
            "UPDATE jobs SET worker_id = 'thief', fence = 'thief-fence', "
            "lease_expires_at = ? WHERE id = 1",
            (time.time() + 60,),
        )
        store._conn.commit()
        await asyncio.sleep(1.2)  # handler finishes; renewal fails; discard
        await pool.request_stop()
        await pool_task

    asyncio.run(run())
    row = store.get_job(1)
    # the stale pool never recorded 'done': the job still belongs to 'thief'
    assert row["status"] == "running"
    assert row["worker_id"] == "thief"
    assert row["result"] in (None, "",)


def test_new_owner_can_claim_after_lease_expiry(store):
    async def slow(payload):
        await asyncio.sleep(10)

    store.enqueue(JobSpec(kind="slow", payload={}, timeout_s=10, max_attempts=1))

    async def run():
        pool = WorkerPool(
            store, handlers={"slow": slow}, concurrency=1,
            lease_s=0.3, heartbeat_interval_s=0.15, reap_interval_s=0.4,
        )
        pool_task = asyncio.create_task(pool.run_forever())
        await asyncio.sleep(0.5)
        # steal mid-run (simulating a lease takeover by another worker)
        store._conn.execute(
            "UPDATE jobs SET worker_id = 'thief', fence = 'thief-fence', "
            "lease_expires_at = ? WHERE id = 1",
            (time.time() - 1,),  # expired lease under 'thief'
        )
        store._conn.commit()
        await pool.request_stop()
        await pool_task

    asyncio.run(run())
    # after the pool stops, the expired-lease job is reaped back to queued
    assert store.reap_expired() == 1
    assert store.counts()["queued"] == 1
