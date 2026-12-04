"""Async worker pool.

Workers pull jobs from a job store (SQLite locally, Redis distributed),
run the handler registered for the job's kind, and record the outcome.

- **Concurrency**: N workers in one asyncio loop; claims are atomic in the
  store, so any number of workers (or machines) can share one store.
- **Crash containment**: handler failures and non-serializable results
  become that job's failure - the pool keeps running.
- **Retries**: failed attempts re-queue with exponential backoff until
  ``max_attempts``, then the job is exhausted.
- **Timeouts**: each attempt is bounded by the job's ``timeout_s``.
- **Leases**: claims carry a lease (owner + expiry); the pool renews it
  while a job runs, and reaps expired leases so jobs abandoned by dead
  workers are requeued automatically.
- **Tool registry**: handlers may be declared as Tools with payload
  validation and per-tool concurrency limits.
"""

import asyncio
import logging
import uuid

from .jobs import retry_delay_s
from .store import JobStore
from .tools import ToolRegistry

logger = logging.getLogger(__name__)

Handler = callable  # async (payload: dict) -> JSON-serializable result


class WorkerPool:
    """Runs queued jobs through registered handlers with N workers."""

    def __init__(
        self,
        store: JobStore,
        handlers: dict | None = None,
        registry: ToolRegistry | None = None,
        concurrency: int = 4,
        backoff_base_s: float = 5.0,
        poll_interval_s: float = 0.05,
        lease_s: float = 60.0,
        heartbeat_interval_s: float = 20.0,
        reap_interval_s: float = 30.0,
        env: str = "",
    ):
        if concurrency < 1:
            raise ValueError(f"concurrency must be >= 1, got {concurrency}.")
        if handlers is None and registry is None:
            raise ValueError("Provide handlers (dict) or registry (ToolRegistry).")
        self.store = store
        self.handlers = dict(handlers or {})
        self.registry = registry
        if registry:
            self.handlers.update(registry.handlers())
        self.concurrency = concurrency
        self.backoff_base_s = backoff_base_s
        self.poll_interval_s = poll_interval_s
        self.lease_s = lease_s
        self.heartbeat_interval_s = heartbeat_interval_s
        self.reap_interval_s = reap_interval_s
        self.env = env
        self.stop_event = asyncio.Event()
        self.worker_id = uuid.uuid4().hex[:12]
        self._semaphores: dict[str, asyncio.Semaphore] = {}
        self._forever = False

    def _semaphore_for(self, kind: str) -> asyncio.Semaphore | None:
        limit = None
        if self.registry:
            tool = self.registry.get(kind)
            if tool and tool.max_concurrency > 0:
                limit = tool.max_concurrency
        if limit is None:
            return None
        if kind not in self._semaphores:
            self._semaphores[kind] = asyncio.Semaphore(limit)
        return self._semaphores[kind]

    async def run_until_idle(self) -> dict[str, int]:
        """Run workers until no unfinished jobs remain; return status counts."""
        self.stop_event.clear()
        self._forever = False
        return await self._run()

    async def run_forever(self):
        """Run workers until stop_event is set; keep polling when idle.

        This is the mode for dedicated worker processes (VPS fleet): the
        pool waits for jobs other machines enqueue.
        """
        self.stop_event.clear()
        self._forever = True
        await self._run()

    async def request_stop(self) -> None:
        """Finish in-flight attempts, then stop the workers."""
        self.stop_event.set()

    async def _run(self) -> dict[str, int]:
        tasks = [
            asyncio.create_task(self._worker_loop(f"worker-{self.worker_id}-{i + 1}"))
            for i in range(self.concurrency)
        ]
        reaper = asyncio.create_task(self._reaper_loop())
        try:
            await asyncio.gather(*tasks)
        finally:
            reaper.cancel()
        return self.store.counts()

    async def _reaper_loop(self):
        """Periodically requeue jobs whose lease expired (dead workers)."""
        while True:
            await asyncio.sleep(self.reap_interval_s)
            try:
                reaped = self.store.reap_expired()
                if reaped:
                    logger.warning("Reaper requeued %d job(s) with expired leases.", reaped)
            except Exception as exc:
                logger.debug("Reaper pass failed: %s", exc)

    async def _worker_loop(self, name: str) -> None:
        logger.debug("%s started.", name)
        while True:
            if self.stop_event.is_set():
                logger.debug("%s stopping.", name)
                return
            job = self.store.claim_next(
                worker_id=self.worker_id, lease_s=self.lease_s, env=self.env
            )
            if job is None:
                if not self._forever and self.store.unfinished_count() == 0:
                    logger.debug("%s found no unfinished jobs; exiting.", name)
                    return
                await asyncio.sleep(self.poll_interval_s)
                continue
            await self._run_job(job)

    async def _run_job(self, job) -> None:
        tool = self.registry.get(job.kind) if self.registry else None
        handler = self.handlers.get(job.kind)
        if handler is None:
            error = f"no handler registered for kind {job.kind!r}"
            logger.error("Job %d: %s", job.id, error)
            self.store.mark_failed(job.id, error)
            return

        # payload validation (Tool declarations)
        if tool is not None:
            error_text = tool.validate_payload(job.payload_dict)
            if error_text:
                self.store.mark_failed(job.id, f"invalid payload: {error_text}")
                logger.error("Job %d: invalid payload - %s", job.id, error_text)
                return

        semaphore = self._semaphore_for(job.kind)
        renew_task = asyncio.create_task(self._renew_lease_loop(job.id))
        try:
            if semaphore is not None:
                async with semaphore:
                    await self._attempt(job, handler)
            else:
                await self._attempt(job, handler)
        finally:
            renew_task.cancel()

    async def _renew_lease_loop(self, job_id: int):
        """Renew this job's lease while it runs (dead-worker protection)."""
        try:
            while True:
                await asyncio.sleep(self.heartbeat_interval_s)
                renewed = self.store.renew_lease(job_id, self.worker_id, self.lease_s)
                if not renewed:
                    logger.warning("Job %d: lease lost (reaped?); continuing attempt.", job_id)
        except asyncio.CancelledError:
            raise

    async def _attempt(self, job, handler):
        try:
            result = await asyncio.wait_for(
                self._invoke(handler, job.payload_dict), timeout=job.timeout_s
            )
        except asyncio.TimeoutError:
            self._record_failure(job, f"attempt timed out after {job.timeout_s:.0f}s")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._record_failure(job, f"{type(exc).__name__}: {exc}")
        else:
            try:
                self.store.mark_done(job.id, result)
            except (TypeError, ValueError) as exc:
                self._record_failure(job, f"result not serializable: {exc}")
            else:
                logger.info("Job %d (%s) done.", job.id, job.kind)

    async def _invoke(self, handler, payload: dict):
        """Call a sync or async handler and return its result."""
        outcome = handler(payload)
        if asyncio.iscoroutine(outcome) or isinstance(outcome, asyncio.Future):
            return await outcome
        return outcome

    def _record_failure(self, job, error: str) -> None:
        if job.attempts >= job.max_attempts:
            logger.warning("Job %d (%s) exhausted after %d attempts: %s",
                           job.id, job.kind, job.attempts, error)
            self.store.mark_exhausted(job.id, error)
            return
        delay = retry_delay_s(job.attempts, self.backoff_base_s)
        logger.warning("Job %d (%s) attempt %d/%d failed: %s (retry in %.1fs)",
                       job.id, job.kind, job.attempts, job.max_attempts, error, delay)
        self.store.mark_retry(job.id, error, delay)
