"""Redis-backed job store for distributed fleets.

Drop-in replacement for :class:`~fleet.store.JobStore` with the same
interface, so :class:`~fleet.worker.WorkerPool` (and anything else) runs
unchanged against either backend:

    local machine:  JobStore("fleet.db")
    distributed:    RedisJobStore.from_url("redis://vps-host:6379/0")

Data layout (prefix ``fleet:``, configurable via ``prefix=``):
    ``<p>job:{id}``   JSON blob of the full job record
    ``<p>ready``      list of job ids ready to claim (FIFO)
    ``<p>delayed``    zset of job ids, score = earliest retry time
    ``<p>seq``        id counter

Claiming is atomic across processes and machines via a Lua script (check
the delayed set for due retries, then pop the ready list, mark running) -
Redis executes Lua scripts serially, so two workers can never claim the
same job. ``mark_retry`` schedules the job in the delayed set with its
backoff; ``counts`` scans the job blobs (fine to tens of thousands of
jobs; a production deployment at larger scale would keep a status set).

Requires the ``redis`` package (``pip install redis``). Tests run against
``fakeredis`` - no server needed; point ``from_url`` at a real Redis on
the VPS for distributed operation.
"""

import json
import time

from .exceptions import StoreError
from .jobs import (
    STATUS_DONE,
    STATUS_EXHAUSTED,
    STATUS_FAILED,
    STATUS_QUEUED,
    STATUS_RUNNING,
    TERMINAL_STATUSES,
    Job,
    JobSpec,
    now,
)

# Atomic claim: move any due delayed job to ready, pop one id, mark it
# running. KEYS: delayed, ready. ARGV: prefix, now, running.
_CLAIM_LUA = """
local due = redis.call('ZRANGEBYSCORE', KEYS[1], '-inf', ARGV[2], 'LIMIT', 0, 1)
if #due > 0 then
    redis.call('ZREM', KEYS[1], due[1])
    redis.call('RPUSH', KEYS[2], due[1])
end
local id = redis.call('LPOP', KEYS[2])
if not id then return nil end
local key = ARGV[1] .. 'job:' .. id
local blob = redis.call('GET', key)
if not blob then return nil end
local job = cjson.decode(blob)
job['status'] = ARGV[3]
job['attempts'] = job['attempts'] + 1
job['started_at'] = tonumber(ARGV[2])
local updated = cjson.encode(job)
redis.call('SET', key, updated)
return updated
"""


class RedisJobStore:
    """Same interface as JobStore, backed by Redis for multi-machine fleets."""

    def __init__(self, client, prefix: str = "fleet:"):
        self._r = client
        self.prefix = prefix
        self._claim = self._r.register_script(_CLAIM_LUA)

    @classmethod
    def from_url(cls, url: str, prefix: str = "fleet:") -> "RedisJobStore":
        try:
            import redis
        except ImportError as exc:  # pragma: no cover
            raise StoreError("The 'redis' package is required: pip install redis") from exc
        try:
            client = redis.Redis.from_url(url, decode_responses=True)
            client.ping()
        except Exception as exc:
            raise StoreError(f"Could not connect to Redis at {url!r}: {exc}") from exc
        return cls(client, prefix=prefix)

    # -- internal helpers -------------------------------------------------

    def _key_job(self, job_id) -> str:
        return f"{self.prefix}job:{job_id}"

    def _set_job(self, record: dict) -> None:
        self._r.set(self._key_job(record["id"]), json.dumps(record))

    def _get_record(self, job_id) -> dict | None:
        blob = self._r.get(self._key_job(job_id))
        return json.loads(blob) if blob else None

    # -- writing ----------------------------------------------------------

    def enqueue(self, spec: JobSpec) -> int:
        job_id = self._r.incr(f"{self.prefix}seq")
        record = {
            "id": job_id,
            "kind": spec.kind,
            "payload": json.dumps(spec.payload),
            "status": STATUS_QUEUED,
            "attempts": 0,
            "max_attempts": spec.max_attempts,
            "timeout_s": spec.timeout_s,
            "next_attempt_at": None,
            "last_error": None,
            "result": None,
            "created_at": now(),
            "started_at": None,
            "finished_at": None,
        }
        self._set_job(record)
        self._r.rpush(f"{self.prefix}ready", job_id)
        return job_id

    def claim_next(self) -> Job | None:
        blob = self._claim(
            keys=[f"{self.prefix}delayed", f"{self.prefix}ready"],
            args=[self.prefix, now(), STATUS_RUNNING],
        )
        if not blob:
            return None
        record = json.loads(blob)
        return Job(
            id=record["id"],
            kind=record["kind"],
            payload=json.loads(record["payload"]),
            status=STATUS_RUNNING,
            attempts=record["attempts"],
            max_attempts=record["max_attempts"],
            timeout_s=record["timeout_s"],
        )

    def mark_done(self, job_id: int, result) -> None:
        record = self._get_record(job_id)
        if record is None:
            return
        record.update(status=STATUS_DONE, result=json.dumps(result), finished_at=now())
        self._set_job(record)

    def mark_retry(self, job_id: int, error: str, delay_s: float) -> None:
        record = self._get_record(job_id)
        if record is None:
            return
        next_at = now() + max(delay_s, 0.0)
        record.update(status=STATUS_QUEUED, last_error=error, next_attempt_at=next_at, started_at=None)
        self._set_job(record)
        self._r.zadd(f"{self.prefix}delayed", {job_id: next_at})

    def mark_exhausted(self, job_id: int, error: str) -> None:
        record = self._get_record(job_id)
        if record is None:
            return
        record.update(status=STATUS_EXHAUSTED, last_error=error, finished_at=now())
        self._set_job(record)

    def mark_failed(self, job_id: int, error: str) -> None:
        record = self._get_record(job_id)
        if record is None:
            return
        record.update(status=STATUS_FAILED, last_error=error, finished_at=now())
        self._set_job(record)

    def requeue_running(self) -> int:
        count = 0
        for key in self._r.scan_iter(f"{self.prefix}job:*"):
            record = json.loads(self._r.get(key))
            if record["status"] == STATUS_RUNNING:
                record["status"] = STATUS_QUEUED
                record["started_at"] = None
                self._set_job(record)
                self._r.rpush(f"{self.prefix}ready", record["id"])
                count += 1
        return count

    # -- reading ----------------------------------------------------------

    def get_job(self, job_id: int) -> dict | None:
        record = self._get_record(job_id)
        if record is None:
            return None
        out = dict(record)
        return out

    def counts(self) -> dict[str, int]:
        tally = {status: 0 for status in (STATUS_QUEUED, STATUS_RUNNING, STATUS_DONE, STATUS_EXHAUSTED, STATUS_FAILED)}
        for key in self._r.scan_iter(f"{self.prefix}job:*"):
            record = json.loads(self._r.get(key))
            if record["status"] in tally:
                tally[record["status"]] += 1
        return tally

    def unfinished_count(self) -> int:
        counts = self.counts()
        return counts[STATUS_QUEUED] + counts[STATUS_RUNNING]
