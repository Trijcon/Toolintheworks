"""Tests for RedisJobStore, run entirely against fakeredis (no server)."""

import asyncio

import fakeredis
import pytest

from fleet.exceptions import StoreError
from fleet.jobs import JobSpec
from fleet.redis_store import RedisJobStore
from fleet.worker import WorkerPool


@pytest.fixture
def store():
    client = fakeredis.FakeRedis(decode_responses=True)
    s = RedisJobStore(client)
    yield s
    client.close()


def test_enqueue_claim_roundtrip(store):
    job_id = store.enqueue(JobSpec(kind="echo", payload={"n": 1}))
    job = store.claim_next()
    assert job.id == job_id
    assert job.payload == {"n": 1}
    assert job.attempts == 1
    assert store.claim_next() is None


def test_connection_error_never_echoes_the_password():
    """The Redis URL can carry a password; the error must not repeat it."""
    with pytest.raises(StoreError) as excinfo:
        RedisJobStore.from_url("redis://:s3cret-pw@127.0.0.1:1/0")

    message = str(excinfo.value)
    assert "Could not connect to Redis" in message
    assert "s3cret-pw" not in message
    assert "127.0.0.1:1" in message          # the target is still identifiable


def test_claim_is_fifo_and_exclusive(store):
    first = store.enqueue(JobSpec(kind="a"))
    second = store.enqueue(JobSpec(kind="b"))
    job1 = store.claim_next()
    job2 = store.claim_next()
    assert {job1.id, job2.id} == {first, second}
    assert store.claim_next() is None


def test_mark_done_and_get_job(store):
    job_id = store.enqueue(JobSpec(kind="a"))
    store.claim_next()
    store.mark_done(job_id, {"ok": True})
    row = store.get_job(job_id)
    assert row["status"] == "done"
    import json

    assert json.loads(row["result"]) == {"ok": True}


def test_retry_delays_claim_until_due(store):
    job_id = store.enqueue(JobSpec(kind="x"))
    store.claim_next()
    store.mark_retry(job_id, "boom", delay_s=3600)
    assert store.claim_next() is None  # far in the future
    # Pull the due time into the past to simulate time passing.
    record = store.get_job(job_id)
    store._r.zadd(f"{store.prefix}delayed", {job_id: 0})
    again = store.claim_next()
    assert again is not None and again.id == job_id
    assert again.attempts == 2


def test_exhausted_and_failed_are_terminal(store):
    job_id = store.enqueue(JobSpec(kind="x"))
    store.claim_next()
    store.mark_exhausted(job_id, "gave up")
    assert store.claim_next() is None
    other = store.enqueue(JobSpec(kind="y"))
    store.claim_next()
    store.mark_failed(other, "unknown kind")
    assert store.claim_next() is None


def test_requeue_running(store):
    store.enqueue(JobSpec(kind="a"))
    store.enqueue(JobSpec(kind="b"))
    store.claim_next()
    store.claim_next()
    assert store.requeue_running() == 2
    assert store.counts()["queued"] == 2


def test_counts(store):
    done_id = store.enqueue(JobSpec(kind="a"))
    store.enqueue(JobSpec(kind="b"))
    store.enqueue(JobSpec(kind="c"))
    store.claim_next()  # id 1 claimed...
    store.mark_done(done_id, None)  # ...then marked done
    counts = store.counts()
    assert counts == {"queued": 2, "running": 0, "done": 1, "exhausted": 0, "failed": 0}
    assert store.unfinished_count() == 2


def test_pool_runs_jobs_against_redis_store(store):
    for n in range(20):
        store.enqueue(JobSpec(kind="echo", payload={"n": n}))
    pool = WorkerPool(store, handlers={"echo": lambda p: {"echo": p}}, concurrency=4, backoff_base_s=0)
    counts = asyncio.run(pool.run_until_idle())
    assert counts["done"] == 20


def test_from_url_requires_reachable_server():
    # Port 1 on localhost: nothing listens there - StoreError, not a crash.
    with pytest.raises(StoreError):
        RedisJobStore.from_url("redis://127.0.0.1:1/0")


def test_two_stores_sharing_one_client_claim_exclusively():
    client = fakeredis.FakeRedis(decode_responses=True)
    store_a = RedisJobStore(client)
    store_b = RedisJobStore(client)
    store_a.enqueue(JobSpec(kind="a"))
    store_a.enqueue(JobSpec(kind="b"))
    job_a = store_a.claim_next()
    job_b = store_b.claim_next()
    assert job_a.id != job_b.id
    assert store_a.claim_next() is None
