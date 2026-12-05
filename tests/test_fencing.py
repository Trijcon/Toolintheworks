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
        with store._lock:      # the connection is shared with worker threads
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
        # steal mid-run (simulating a lease takeover by another worker);
        # the store's lock: a concurrent renew must not commit this transaction
        with store._lock:
            store._conn.execute(
                "UPDATE jobs SET worker_id = 'thief', fence = 'thief-fence', "
                "lease_expires_at = ? WHERE id = 1",
                (time.time() - 1,),  # expired lease under 'thief'
            )
            store._conn.commit()
        await pool.request_stop()
        await pool_task

    asyncio.run(run())
    # the lease is expired and nobody holds the job any more. Whether the
    # pool's own reaper managed to requeue it before stopping is a race
    # between its tick and the stop - both orders are correct - so the
    # invariant is: one reap pass over a stopped pool leaves it queued
    store.reap_expired()
    assert store.reap_expired() == 0          # nothing left to reap
    assert store.counts()["queued"] == 1


def test_a_renew_that_keeps_failing_gives_the_attempt_up(store):
    """A worker that cannot confirm its lease for a whole lease period
    stops the attempt - it may no longer be the job's owner."""
    import asyncio as aio

    started = aio.Event()
    released = aio.Event()

    async def slow(payload):
        started.set()
        for _ in range(600):
            await aio.sleep(0.05)
            if released.is_set():
                return {"stopped": True}
    store.enqueue(JobSpec(kind="slow", payload={}, timeout_s=30, max_attempts=1))

    async def run():
        pool = WorkerPool(
            store, handlers={"slow": slow}, concurrency=1,
            lease_s=0.2, heartbeat_interval_s=0.05, reap_interval_s=30,
        )
        pool_task = aio.create_task(pool.run_forever())
        await aio.wait_for(started.wait(), 5)
        # the fence changes under it: from now on no renew can be confirmed
        store._conn.execute("UPDATE jobs SET fence = 'someone-else'")
        store._conn.commit()
        # the attempt is given up within a lease period (long before its
        # 30s timeout), and the worker is back polling, still alive
        await aio.sleep(0.6)
        assert not pool_task.done()                      # the pool survived the loss
        assert store.get_job(1)["fence"] == "someone-else"   # it recorded nothing
        await pool.request_stop(drain_timeout_s=1)
        await aio.wait_for(pool_task, 5)
        released.set()

    aio.run(run())
    # nothing was recorded by the worker that lost the job; the reaper can
    # hand it to a new owner
    job = store.get_job(1)
    assert job["status"] == "running" and job["fence"] == "someone-else"
    assert store.reap_expired() == 1
    assert store.counts()["queued"] == 1


def test_a_store_blip_during_a_renew_does_not_kill_the_attempt(store):
    """One failed renew (a store hiccup) is not a lost lease: the attempt
    keeps running while confirmation still arrives inside the period."""
    import asyncio as aio

    started = aio.Event()
    done = aio.Event()
    calls = {"n": 0}
    real_renew = store.renew_lease

    def flaky_renew(job_id, fence, lease_s):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("store blip")
        return real_renew(job_id, fence, lease_s)

    async def handler(payload):
        started.set()
        for _ in range(200):
            await aio.sleep(0.05)
            if done.is_set():
                return {"ok": True}
    store.enqueue(JobSpec(kind="h", payload={}, timeout_s=30, max_attempts=1))
    store.renew_lease = flaky_renew

    async def run():
        pool = WorkerPool(
            store, handlers={"h": handler}, concurrency=1,
            lease_s=1.0, heartbeat_interval_s=0.05, reap_interval_s=30,
        )
        pool_task = aio.create_task(pool.run_forever())
        await aio.wait_for(started.wait(), 5)
        await aio.sleep(0.5)                   # several renew ticks, one of them broken
        done.set()
        # the attempt survives the blip and completes normally
        for _ in range(40):
            if store.get_job(1)["status"] == "done":
                break
            await aio.sleep(0.1)
        assert store.get_job(1)["status"] == "done"   # the blip never stopped it
        assert not pool_task.done()                   # the pool is still serving
        await pool.request_stop(drain_timeout_s=2)
        await aio.wait_for(pool_task, 5)

    aio.run(run())
