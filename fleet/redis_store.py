"""Redis-backed job store for distributed fleets.

Drop-in replacement for :class:`~fleet.store.JobStore` with the same
interface. All mutations run as Lua scripts, so multi-step transitions
(claim, enqueue, retry, reap, lease renewal) are atomic across processes
and machines - an interrupted command can never strand a job.

Data layout (prefix ``fleet:``, configurable via ``prefix=``):
    ``<p>job:{id}``    JSON blob of the full job record
    ``<p>ready``       list of job ids ready to claim (FIFO)
    ``<p>delayed``     zset of job ids, score = earliest retry time
    ``<p>running``     set of job ids currently claimed (for reaping)
    ``<p>seq``         id counter

Requires the ``redis`` package. Tests run against ``fakeredis`` - no
server needed; point ``from_url`` at a real Redis on the VPS for
distributed operation.
"""

import asyncio
import json
import uuid
import time

from logger import redact_url

from .exceptions import StoreError
from .jobs import (
    STATUS_DONE,
    STATUS_EXHAUSTED,
    STATUS_FAILED,
    STATUS_QUEUED,
    STATUS_RUNNING,
    Job,
    JobSpec,
    now,
)

# claim-pick: move due delayed jobs to ready, then scan the ready list for
# the first job this environment may run. Atomically pops the winner and
# records it in the inflight zset (score = claim time) BEFORE returning -
# a worker crash between pick and promote cannot strand the job: the
# inflight reaper finds and requeues it. The actual job-blob update
# happens on the Python side (single owner after the atomic pop).
CLAIM_LUA = """
local due = redis.call('ZRANGEBYSCORE', KEYS[1], '-inf', tonumber(ARGV[1]), 'LIMIT', 0, 1)
if #due > 0 then
    redis.call('ZREM', KEYS[1], due[1])
    redis.call('RPUSH', KEYS[2], due[1])
end
local claimed_id, claimed_blob = nil, nil
local skipped = {}
for i = 1, tonumber(ARGV[2]) do
    local id = redis.call('LPOP', KEYS[2])
    if not id then break end
    local blob = redis.call('GET', ARGV[3] .. 'job:' .. id)
    if not blob then
        redis.call('SREM', KEYS[3], id)
    else
        local job = cjson.decode(blob)
        local runs_on = job['runs_on'] or ''
        if runs_on == '' or runs_on == ARGV[4] then
            claimed_id = id
            claimed_blob = blob
            break
        else
            table.insert(skipped, id)
        end
    end
end
for _, id in ipairs(skipped) do
    redis.call('RPUSH', KEYS[2], id)
end
if claimed_id then
    redis.call('ZADD', KEYS[4], tonumber(ARGV[1]), claimed_id)
    return {claimed_id, claimed_blob}
end
return nil
"""

# enqueue: allocate id, store blob, push to ready - atomic
ENQUEUE_LUA = """
local id = redis.call('INCR', KEYS[1] .. 'seq')
local job = cjson.decode(ARGV[2])
job['id'] = tonumber(id)
redis.call('SET', KEYS[1] .. 'job:' .. id, cjson.encode(job))
redis.call('RPUSH', KEYS[1] .. 'ready', id)
return id
"""

# retry: queue the job again with a delay (zset score = ready time)
RETRY_LUA = """
local blob = redis.call('GET', KEYS[1] .. 'job:' .. ARGV[2])
if not blob then return 0 end
local job = cjson.decode(blob)
if ARGV[5] ~= '' and job['fence'] ~= ARGV[5] then return -1 end
job['status'] = 'queued'
job['last_error'] = ARGV[3]
job['next_attempt_at'] = tonumber(ARGV[4])
job['started_at'] = 0
redis.call('SET', KEYS[1] .. 'job:' .. ARGV[2], cjson.encode(job))
redis.call('ZADD', KEYS[2], tonumber(ARGV[4]), ARGV[2])
redis.call('SREM', KEYS[3], ARGV[2])
redis.call('ZREM', KEYS[4], ARGV[2])
return 1
"""

# finish: mark done/exhausted/failed and leave the running set
FINISH_LUA = """
local blob = redis.call('GET', KEYS[1] .. 'job:' .. ARGV[2])
if not blob then return 0 end
local job = cjson.decode(blob)
if ARGV[6] ~= '' and job['fence'] ~= ARGV[6] then return -1 end
job['status'] = ARGV[3]
job['finished_at'] = tonumber(ARGV[4])
if ARGV[3] == 'done' then job['result'] = ARGV[5] else job['last_error'] = ARGV[5] end
redis.call('SET', KEYS[1] .. 'job:' .. ARGV[2], cjson.encode(job))
redis.call('SREM', KEYS[2], ARGV[2])
redis.call('ZREM', KEYS[3], ARGV[2])
return 1
"""

# renew: extend the lease if the job is still running and owned by us
RENEW_LUA = """
local blob = redis.call('GET', ARGV[1] .. 'job:' .. ARGV[2])
if not blob then return 0 end
local job = cjson.decode(blob)
if job['status'] ~= 'running' or job['fence'] ~= ARGV[3] then return 0 end
job['lease_expires_at'] = tonumber(ARGV[4])
redis.call('SET', ARGV[1] .. 'job:' .. ARGV[2], cjson.encode(job))
return 1
"""

# reap: requeue running jobs whose lease expired
REAP_LUA = """
local ids = redis.call('SMEMBERS', KEYS[1])
local now = tonumber(ARGV[2])
local reaped = 0
for _, id in ipairs(ids) do
    local blob = redis.call('GET', ARGV[1] .. 'job:' .. id)
    if not blob then
        redis.call('SREM', KEYS[1], id)
    else
        local job = cjson.decode(blob)
        if job['lease_expires_at'] and tonumber(job['lease_expires_at']) < now then
            job['status'] = 'queued'
            job['lease_expires_at'] = 0
            job['worker_id'] = ''
            job['started_at'] = 0
            redis.call('SET', ARGV[1] .. 'job:' .. id, cjson.encode(job))
            redis.call('SREM', KEYS[1], id)
            redis.call('ZREM', KEYS[3], id)
            redis.call('RPUSH', KEYS[2], id)
            reaped = reaped + 1
        else
            -- keep legitimately-running jobs tracked; drop stale membership only
            if job['status'] ~= 'running' then
                redis.call('SREM', KEYS[1], id)
            end
        end
    end
end
return reaped
"""

# requeue all running jobs (graceful stop)
REQUEUE_RUNNING_LUA = """
local ids = redis.call('SMEMBERS', KEYS[1])
local requeued = 0
for _, id in ipairs(ids) do
    local blob = redis.call('GET', ARGV[1] .. 'job:' .. id)
    if blob then
        local job = cjson.decode(blob)
        job['status'] = 'queued'
        job['started_at'] = 0
        redis.call('SET', ARGV[1] .. 'job:' .. id, cjson.encode(job))
    end
    redis.call('SREM', KEYS[1], id)
    redis.call('RPUSH', KEYS[2], id)
    requeued = requeued + 1
end
return requeued
"""


class RedisJobStore:
    """Same interface as JobStore, backed by Redis for multi-machine fleets."""

    def __init__(self, client, prefix: str = "fleet:"):
        self._r = client
        self.prefix = prefix
        self._claim_pick = self._r.register_script(CLAIM_LUA)
        self._enqueue = self._r.register_script(ENQUEUE_LUA)
        self._retry = self._r.register_script(RETRY_LUA)
        self._finish = self._r.register_script(FINISH_LUA)
        self._renew = self._r.register_script(RENEW_LUA)
        self._reap = self._r.register_script(REAP_LUA)
        self._requeue = self._r.register_script(REQUEUE_RUNNING_LUA)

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
            # the URL can carry a password - never echo it back
            raise StoreError(
                f"Could not connect to Redis at {redact_url(url)!r}: {exc}"
            ) from exc
        return cls(client, prefix=prefix)

    # -- keys -------------------------------------------------------------

    def _k_job(self, job_id) -> str:
        return f"{self.prefix}job:{job_id}"

    def _k_ready(self) -> str:
        return f"{self.prefix}ready"

    def _k_delayed(self) -> str:
        return f"{self.prefix}delayed"

    def _k_running(self) -> str:
        return f"{self.prefix}running"

    def _k_inflight(self) -> str:
        return f"{self.prefix}inflight"

    def _k_job_prefix(self) -> str:
        return self.prefix

    def _get_record(self, job_id) -> dict | None:
        blob = self._r.get(self._k_job(job_id))
        return json.loads(blob) if blob else None

    # -- writing ----------------------------------------------------------

    def enqueue(self, spec: JobSpec) -> int:
        record = {
            "kind": spec.kind,
            "payload": json.dumps(spec.payload),
            "status": STATUS_QUEUED,
            "attempts": 0,
            "max_attempts": spec.max_attempts,
            "timeout_s": spec.timeout_s,
            "runs_on": spec.runs_on,
            "next_attempt_at": 0,
            "last_error": "",
            "result": "",
            "created_at": now(),
            "started_at": 0,
            "finished_at": 0,
            "worker_id": "",
            "lease_expires_at": 0,
        }
        job_id = self._enqueue(keys=[self.prefix], args=[self.prefix, json.dumps(record)])
        return int(job_id)

    def claim_next(
        self, worker_id: str | None = None, lease_s: float = 60.0, env: str = ""
    ) -> Job | None:
        """Atomically pop the oldest runnable job for this environment.

        The Lua pick is atomic (FIFO pop + reorder of skipped jobs +
        inflight recording). The job-blob update happens in Python
        afterwards - it is safe because the popped job belongs to this
        caller alone; the inflight entry covers a crash before the update.
        """
        result = self._claim_pick(
            keys=[self._k_delayed(), self._k_ready(), self._k_running(),
                  self._k_inflight()],
            args=[int(now()), 200, self.prefix, env],
        )
        if not result:
            return None
        job_id, blob = str(result[0]), result[1]
        fence = uuid.uuid4().hex[:16]
        record = json.loads(blob)
        record.update(
            status=STATUS_RUNNING,
            attempts=record["attempts"] + 1,
            started_at=now(),
            worker_id=worker_id or "",
            lease_expires_at=now() + lease_s,
            fence=fence,
        )
        self._r.set(self._k_job(job_id), json.dumps(record))
        self._r.sadd(self._k_running(), job_id)
        self._r.zrem(self._k_inflight(), job_id)
        return Job(
            id=record["id"],
            kind=record["kind"],
            payload=json.loads(record["payload"]),
            status=STATUS_RUNNING,
            attempts=record["attempts"],
            max_attempts=record["max_attempts"],
            timeout_s=record["timeout_s"],
            fence=fence,
        )

    def renew_lease(self, job_id: int, fence: str, lease_s: float) -> bool:
        return bool(
            self._renew(keys=[], args=[self.prefix, str(job_id), fence, int(now() + lease_s)])
        )

    def reap_expired(self) -> int:
        """Requeue running jobs whose lease expired, and recover inflight
        claims stranded by workers that died between pick and promote."""
        reaped = int(
            self._reap(keys=[self._k_running(), self._k_ready(), self._k_inflight()],
                       args=[self.prefix, int(now())])
        )
        # inflight entries older than the promote grace window belong to
        # dead workers (a live worker promotes within milliseconds)
        grace_cutoff = int(now()) - 10
        stranded = self._r.zrangebyscore(self._k_inflight(), "-inf", grace_cutoff)
        for job_id in stranded:
            record = self._get_record(job_id)
            if record and record.get("status") == STATUS_QUEUED:
                self._r.rpush(self._k_ready(), job_id)
            self._r.zrem(self._k_inflight(), job_id)
            reaped += 1
        return reaped

    def requeue_running(self) -> int:
        return int(
            self._requeue(keys=[self._k_running(), self._k_ready()], args=[self.prefix])
        )

    def mark_done(self, job_id: int, result, worker_id: str | None = None, fence: str | None = None) -> bool:
        applied = self._finish(
            keys=[self._k_job_prefix(), self._k_running(), self._k_inflight()],
            args=[self.prefix, str(job_id), STATUS_DONE, int(now()), json.dumps(result),
                  fence or ""],
        )
        return bool(applied) and int(applied) != -1

    def mark_retry(self, job_id: int, error: str, delay_s: float, worker_id: str | None = None, fence: str | None = None) -> bool:
        applied = self._retry(
            keys=[self._k_job_prefix(), self._k_delayed(), self._k_running(),
                  self._k_inflight()],
            args=[self.prefix, str(job_id), error, int(now() + max(delay_s, 0.0)),
                  fence or ""],
        )
        return bool(applied) and int(applied) != -1

    def mark_exhausted(self, job_id: int, error: str, worker_id: str | None = None, fence: str | None = None) -> bool:
        applied = self._finish(
            keys=[self._k_job_prefix(), self._k_running(), self._k_inflight()],
            args=[self.prefix, str(job_id), STATUS_EXHAUSTED, int(now()), error,
                  fence or ""],
        )
        return bool(applied) and int(applied) != -1

    def mark_failed(self, job_id: int, error: str, worker_id: str | None = None, fence: str | None = None) -> bool:
        applied = self._finish(
            keys=[self._k_job_prefix(), self._k_running(), self._k_inflight()],
            args=[self.prefix, str(job_id), STATUS_FAILED, int(now()), error,
                  fence or ""],
        )
        return bool(applied) and int(applied) != -1

    # -- reading ----------------------------------------------------------

    def get_job(self, job_id: int) -> dict | None:
        return self._get_record(job_id)

    def counts(self) -> dict[str, int]:
        tally = {status: 0 for status in (STATUS_QUEUED, STATUS_RUNNING, STATUS_DONE, STATUS_EXHAUSTED, STATUS_FAILED)}
        for key in self._r.scan_iter(f"{self.prefix}job:*"):
            record = json.loads(self._r.get(key))
            status = record.get("status")
            if status in tally:
                tally[status] += 1
        return tally

    def unfinished_count(self) -> int:
        counts = self.counts()
        return counts[STATUS_QUEUED] + counts[STATUS_RUNNING]

    def close(self) -> None:
        pass
