"""Async worker pool.

Workers pull jobs from a job store (SQLite locally, Redis distributed),
run the handler registered for the job's kind, and record the outcome.

- **Concurrency**: N workers in one asyncio loop; claims are atomic in the
  store, so any number of workers (or machines) can share one store.
- **Environment routing**: workers carry an ``env`` tag and only claim
  jobs whose ``runs_on`` is empty or matches.
- **Crash containment**: handler failures and non-serializable results
  become that job's failure - the pool keeps running.
- **Retries**: failed attempts re-queue with exponential backoff until
  ``max_attempts``, then the job is exhausted.
- **Timeouts**: each attempt is bounded by the job's ``timeout_s``.
- **Leases + fencing**: claims carry a lease renewed by heartbeat; if the
  lease is lost mid-run the attempt is cancelled and nothing is recorded
  (the new owner runs the job), and completion/retry updates are fenced
  against stale workers by the store.
- **Tool registry**: handlers may be declared as Tools with payload
  validation and per-tool concurrency limits.
- **Off-loop store I/O**: all store calls run in a worker thread, so a
  slow Redis never blocks the event loop (and the heartbeats with it).
"""

import asyncio
import logging
import time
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
        self._inflight: set[asyncio.Task] = set()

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

    async def _st(self, fn, *args, **kwargs):
        """Run a store call off the event loop (Redis I/O must not block)."""
        return await asyncio.to_thread(fn, *args, **kwargs)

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

    async def request_stop(self, *, drain_timeout_s: float | None = None) -> None:
        """Finish in-flight attempts, then stop the workers.

        With ``drain_timeout_s``, an attempt still running after that long
        is cancelled: the job is abandoned with its lease, so a reaper (or
        another worker) picks it up instead of the shutdown waiting out a
        long timeout. Without it the shutdown waits as long as the longest
        attempt can run.
        """
        self.stop_event.set()
        if drain_timeout_s is None:
            return
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(drain_timeout_s, 0.0)
        for task in self._inflight:
            wait = deadline - loop.time()
            if wait <= 0:
                task.cancel()
            elif not task.done():
                await asyncio.wait({task}, timeout=wait)
                if not task.done():
                    task.cancel()

    async def _run(self) -> dict[str, int]:
        tasks = [
            asyncio.create_task(self._worker_loop(f"{self.worker_id}-{i + 1}"))
            for i in range(self.concurrency)
        ]
        reaper = asyncio.create_task(self._reaper_loop())
        try:
            await asyncio.gather(*tasks)
        finally:
            reaper.cancel()
        return await self._st(self.store.counts)

    async def _reaper_loop(self):
        """Periodically requeue jobs whose lease expired (dead workers)."""
        while True:
            await asyncio.sleep(self.reap_interval_s)
            try:
                reaped = await self._st(self.store.reap_expired)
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
            job = await self._st(
                self.store.claim_next,
                worker_id=self.worker_id,
                lease_s=self.lease_s,
                env=self.env,
            )
            if job is None:
                if not self._forever and await self._st(self.store.unfinished_count) == 0:
                    logger.debug("%s found no unfinished jobs; exiting.", name)
                    return
                await asyncio.sleep(self.poll_interval_s)
                continue
            await self._run_job(job)

    async def _run_job(self, job):
        handler = self.handlers.get(job.kind)
        if handler is None:
            error = f"no handler registered for kind {job.kind!r}"
            logger.error("Job %d: %s", job.id, error)
            await self._st(
                self.store.mark_failed, job.id, error, self.worker_id, job.fence
            )
            return

        # payload validation (Tool declarations)
        if self.registry:
            tool = self.registry.get(job.kind)
            if tool is not None:
                error_text = tool.validate_payload(job.payload_dict)
                if error_text:
                    await self._st(
                        self.store.mark_failed,
                        job.id,
                        f"invalid payload: {error_text}",
                        self.worker_id,
                        job.fence,
                    )
                    logger.error("Job %d: invalid payload - %s", job.id, error_text)
                    return

        semaphore = self._semaphore_for(job.kind)
        if semaphore is not None:
            async with semaphore:
                await self._execute(job, handler)
        else:
            await self._execute(job, handler)

    async def _execute(self, job, handler):
        attempt = asyncio.create_task(self._attempt(job, handler))
        lease_lost = asyncio.Event()
        renew_task = asyncio.create_task(self._renew_loop(job, attempt, lease_lost))
        self._inflight.add(attempt)
        attempt.add_done_callback(self._inflight.discard)
        try:
            await attempt
        except asyncio.CancelledError:
            await renew_task
            if lease_lost.is_set():
                logger.warning(
                    "Job %d (%s): lease lost mid-run; attempt abandoned - "
                    "the new owner will run it.",
                    job.id, job.kind,
                )
                return
            raise
        finally:
            renew_task.cancel()

    async def _renew_loop(self, job, attempt: asyncio.Task, lease_lost: asyncio.Event):
        """Keep the lease while the job runs; give the attempt up when it
        is lost.

        A renew that errors (a store blip) is retried: the lease is only
        gone for good once no renew has been CONFIRMED for a whole lease
        period - by then another worker may lawfully hold the job, so the
        attempt is cancelled and nothing is recorded. A renew loop that
        dies without this would leave the job running unowned until its
        timeout, which is why an unexpected death is caught here too.
        """
        confirmed = time.monotonic()
        try:
            while True:
                await asyncio.sleep(self.heartbeat_interval_s)
                try:
                    if await self._st(self.store.renew_lease, job.id, job.fence, self.lease_s):
                        confirmed = time.monotonic()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("Job %d (%s): lease renew failed (%s); the store will be "
                                   "retried", job.id, job.kind, exc)
                if time.monotonic() - confirmed > self.lease_s:
                    lease_lost.set()
                    attempt.cancel()
                    return
        except asyncio.CancelledError:
            return
        except Exception:
            # the loop itself broke: stop holding a lease nobody confirms
            logger.exception("Job %d (%s): lease renew loop broke; giving the attempt up",
                             job.id, job.kind)
            lease_lost.set()
            attempt.cancel()

    async def _attempt(self, job, handler):
        try:
            result = await asyncio.wait_for(
                self._invoke(handler, job.payload_dict), timeout=job.timeout_s
            )
        except asyncio.TimeoutError:
            await self._record_failure(job, f"attempt timed out after {job.timeout_s:.0f}s")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self._record_failure(job, f"{type(exc).__name__}: {exc}")
        else:
            try:
                applied = await self._st(
                    self.store.mark_done, job.id, result, self.worker_id, job.fence
                )
            except (TypeError, ValueError) as exc:
                # A result the ledger cannot store counts as a failed
                # attempt, contained like any other handler failure.
                await self._record_failure(job, f"result not serializable: {exc}")
                return
            if applied is False:
                logger.warning(
                    "Job %d (%s): completion discarded - lease was lost mid-run.",
                    job.id, job.kind,
                )
            else:
                logger.info("Job %d (%s) done.", job.id, job.kind)

    async def _invoke(self, handler, payload: dict):
        """Call a sync or async handler and return its result."""
        outcome = handler(payload)
        if asyncio.iscoroutine(outcome) or isinstance(outcome, asyncio.Future):
            return await outcome
        return outcome

    async def _record_failure(self, job, error: str) -> None:
        if job.attempts >= job.max_attempts:
            logger.warning("Job %d (%s) exhausted after %d attempts: %s",
                           job.id, job.kind, job.attempts, error)
            await self._st(
                self.store.mark_exhausted, job.id, error, self.worker_id, job.fence
            )
            return
        delay = retry_delay_s(job.attempts, self.backoff_base_s)
        logger.warning("Job %d (%s) attempt %d/%d failed: %s (retry in %.1fs)",
                       job.id, job.kind, job.attempts, job.max_attempts, error, delay)
        await self._st(
            self.store.mark_retry, job.id, error, delay, self.worker_id, job.fence
        )
