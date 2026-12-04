"""Async worker pool.

Workers pull jobs from the :class:`~fleet.store.JobStore`, run the handler
registered for the job's kind, and record the outcome. Design properties:

- **Concurrency**: N workers run in one asyncio event loop, each claiming
  jobs atomically, so any number of workers can share one store.
- **Crash containment**: a handler raising anything is recorded as that
  job's failure - the pool itself keeps running, and other jobs proceed.
- **Retries**: a failed attempt returns to the queue with exponential
  backoff until ``max_attempts`` is reached, then the job is exhausted.
- **Timeouts**: each attempt is bounded by the job's ``timeout_s``.
- **Graceful stop**: setting the stop event finishes in-flight attempts
  then returns; ``requeue_running`` covers harder interruptions.
"""

import asyncio
import json
import logging

from .exceptions import UnknownJobKindError
from .jobs import retry_delay_s
from .store import JobStore

logger = logging.getLogger(__name__)

Handler = callable  # async (payload: dict) -> JSON-serializable result


class WorkerPool:
    """Runs queued jobs through registered handlers with N workers."""

    def __init__(
        self,
        store: JobStore,
        handlers: dict,
        concurrency: int = 4,
        backoff_base_s: float = 5.0,
        poll_interval_s: float = 0.05,
    ):
        if concurrency < 1:
            raise ValueError(f"concurrency must be >= 1, got {concurrency}.")
        self.store = store
        self.handlers = handlers
        self.concurrency = concurrency
        self.backoff_base_s = backoff_base_s
        self.poll_interval_s = poll_interval_s
        self.stop_event = asyncio.Event()

    async def run_until_idle(self) -> dict[str, int]:
        """Run workers until no unfinished jobs remain; return status counts."""
        self.stop_event.clear()
        workers = [
            asyncio.create_task(self._worker_loop(f"worker-{i + 1}"))
            for i in range(self.concurrency)
        ]
        await asyncio.gather(*workers)
        return self.store.counts()

    async def request_stop(self) -> None:
        """Finish in-flight attempts, then stop the workers."""
        self.stop_event.set()

    async def _worker_loop(self, name: str) -> None:
        logger.info("%s started (concurrency %d total).", name, self.concurrency)
        while True:
            if self.stop_event.is_set():
                logger.info("%s stopping.", name)
                return
            job = self.store.claim_next()
            if job is None:
                if self.store.unfinished_count() == 0:
                    logger.info("%s found no unfinished jobs; exiting.", name)
                    return
                await asyncio.sleep(self.poll_interval_s)
                continue
            await self._run_job(job)

    async def _run_job(self, job) -> None:
        handler = self.handlers.get(job.kind)
        if handler is None:
            error = f"no handler registered for kind {job.kind!r}"
            logger.error("Job %d: %s", job.id, error)
            self.store.mark_failed(job.id, error)
            return
        try:
            result = await asyncio.wait_for(
                self._invoke(handler, job.payload_dict), timeout=job.timeout_s
            )
        except asyncio.TimeoutError:
            error = f"attempt timed out after {job.timeout_s:.0f}s"
            self._record_failure(job, error)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._record_failure(job, f"{type(exc).__name__}: {exc}")
        else:
            try:
                self.store.mark_done(job.id, result)
            except (TypeError, ValueError) as exc:
                # A result the ledger cannot store counts as a failed
                # attempt, contained like any other handler failure.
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
