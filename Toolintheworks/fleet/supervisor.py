"""The recovery supervisor: workflows go on without anyone at the keyboard.

Every workflow run lives in the run store with a status. This supervisor
periodically looks at the runs that are not finished and puts each one
where it belongs:

- ``queued``  -> started (a run a schedule, a CLI or an API created)
- ``running`` -> left alone while its lease is live; a stale lease (its
                 executor died) is taken over
- ``failed``  -> resumed, with exponential backoff between tries, until
                 the failure's own kind says not to: TRANSIENT failures
                 are retried (a site that was down comes back);
                 PERMANENT failures are left (running them again changes
                 nothing); the run's resume limit bounds everything, and
                 a run past it is left for a person, named once
- ``blocked`` -> parked. A human gate is not a technical fault; it ends
                 when a person acts, and the resume after that is still
                 automatic

One supervisor per run database is a deployment choice of the service,
not a correctness need: every executor claims the run it works on (one
conditional UPDATE, safe across processes and machines) and heartbeats
the claim, so of any number of supervisors exactly one ever holds a run,
and a claim left by a dead process goes stale and is taken over.

Everything the supervisor does is written to the run's event log, so the
counts (started, resumed, requeued, parked, exhausted, completed) are
measurable; one-time decisions are said and counted once (a guard on the
log), never per pass.
"""

import asyncio
import logging
import time

from fleet.engine import (
    KIND_HUMAN,
    KIND_PERMANENT,
    WorkflowEngine,
    failure_kind,
)

logger = logging.getLogger(__name__)

EVENTS = {
    "started": "a queued run was taken up",
    "resumed": "a failed run was resumed",
    "requeued": "a stalled run's lease had gone stale; it was taken over",
    "postponed": "a failed run waits for its next retry",
    "exhausted": "a run was left: no more automatic tries",
    "parked": "a run waits for a person",
    "completed": "a run completed",
}


class RecoverySupervisor:
    """Watches the run store and resumes what can go on by itself."""

    def __init__(
        self,
        run_store,
        *,
        workflows: dict,
        poll_interval_s: float = 2.0,
        lease_s: float = 120.0,
        heartbeat_interval_s: float = 15.0,
        backoff_base_s: float = 5.0,
        backoff_cap_s: float = 300.0,
        max_resumes: int = 8,
        concurrency: int = 2,
        executor_id: str = "supervisor",
        runner=None,
        say=None,
        now=time.time,
        sleep=asyncio.sleep,
        tick=None,
    ):
        """``workflows`` maps a run's name to a callable ``spec(params,
        run)`` returning the WorkflowSpec to execute the run with (a run
        whose name has no entry is left alone).

        ``runner``, when given, replaces the built-in engine execution:
        ``await runner(run_id, name, params, run)`` returns the verdict
        ("completed" / "failed" / "blocked"). It is how a service hands
        the supervisor a workflow whose context (browsers, stores) is
        built outside the engine.

        ``tick`` runs at the start of every pass - the service puts the
        schedule bookkeeping there (due schedules queue their runs).
        """
        self.runs = run_store
        self.workflows = dict(workflows)
        self.runner = runner
        self.tick = tick
        self.poll_interval_s = poll_interval_s
        self.lease_s = lease_s
        self.heartbeat_interval_s = heartbeat_interval_s
        self.backoff_base_s = backoff_base_s
        self.backoff_cap_s = backoff_cap_s
        self.max_resumes = max_resumes
        self.concurrency = max(1, int(concurrency))
        self.executor_id = executor_id
        self.say = say or (lambda line: None)
        self.now = now
        self.sleep = sleep
        self.engine = WorkflowEngine(run_store)
        self._stopped = asyncio.Event()
        self._loop_task: asyncio.Task | None = None
        self._active: set[int] = set()
        #: what this supervisor has done; read with :meth:`snapshot`
        self.counts: dict = {key: 0 for key in EVENTS}
        self.started_at = self.now()

    # -- the loop ---------------------------------------------------------

    def start(self) -> asyncio.Task:
        """Run the loop as a task (the service owns the task)."""
        if self._loop_task is not None:
            return self._loop_task
        self._stopped.clear()
        self._loop_task = asyncio.create_task(self.run_forever())
        return self._loop_task

    def stop(self) -> None:
        """Ask the loop to wind down; in-flight resumes finish first."""
        self._stopped.set()

    async def run_forever(self) -> None:
        while not self._stopped.is_set():
            try:
                await self.pass_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Supervisor pass failed; the next pass runs as scheduled.")
            try:
                await asyncio.wait_for(self._stopped.wait(), self.poll_interval_s)
            except asyncio.TimeoutError:
                pass

    async def pass_once(self) -> dict:
        """One look at every open run: take up, resume or leave each one.

        Returns what it did, counted by kind (also accumulated in
        ``self.counts``). A pass that starts a run and sees it complete
        counts both.
        """
        did = {key: 0 for key in EVENTS}
        if self.tick is not None:
            try:
                await self.tick()
            except Exception:
                logger.exception("The pass's tick failed; runs are still considered.")
        open_runs = [run for run in await self.runs.list_runs()
                     if run["status"] in ("queued", "running", "failed", "blocked")]
        for run in open_runs:
            if len(self._active) >= self.concurrency and run["id"] not in self._active:
                continue
            for outcome in await self.consider(run):
                did[outcome] += 1
                self.counts[outcome] += 1
        return did

    # -- deciding what a run needs ---------------------------------------

    async def consider(self, run: dict) -> list:
        """Take one run as far as it can go right now; returns the events
        this decision produced (a possibly empty list of :data:`EVENTS`
        keys). An empty list means: nothing was due for it.
        """
        run_id, name = run["id"], run["name"]
        if self.runner is None and name not in self.workflows:
            return []          # without a runner, the spec factories decide what is ours
        status = run["status"]

        if status == "blocked":
            if run_id in self._active:
                return []
            if await self.runs.has_event(run_id, "parked"):
                return []
            await self.runs.record_event(run_id, "parked", run.get("blocked_reason", ""))
            self.say(f"[runs] #{run_id} {name}: parked - {run.get('blocked_reason', '')} "
                     "(a person acts; the resume afterwards is automatic)")
            return ["parked"]

        if status == "running":
            if run_id in self._active:
                return []
            fresh = await self.runs.get_run(run_id)
            lease_age = (self.now() - (fresh.get("lease_at") or 0)) if fresh else None
            if lease_age is not None and lease_age <= self.lease_s:
                return []                        # a live executor holds it
            # stale: its executor is gone (crashed machine, killed process)
            if not await self.runs.claim_run(run_id, self.executor_id,
                                             stale_after_s=self.lease_s, now=self.now()):
                return []
            await self.runs.record_event(run_id, "requeued", "the lease had gone stale")
            self.say(f"[runs] #{run_id} {name}: took over a stalled run")
            verdict = await self._drive(run_id, name, fresh, retry_failed=True)
            return ["requeued"] + await self._tally(run_id, name, fresh and verdict, verdict)

        # queued or failed
        if run.get("not_before") is not None and self.now() < run["not_before"]:
            return []                            # waiting out its backoff
        if failure_kind(run) == KIND_PERMANENT:
            # running it again changes nothing; said once, when it was learned
            if await self.runs.has_event(run_id, "exhausted"):
                return []
            await self.runs.record_event(run_id, "exhausted",
                                         "a permanent failure: resuming cannot help")
            self.say(f"[runs] #{run_id} {name}: permanent failure - left as it is")
            return ["exhausted"]
        if not await self.runs.claim_run(run_id, self.executor_id,
                                         stale_after_s=self.lease_s, now=self.now()):
            return []
        if status == "failed":
            resumes = run.get("resumes") or 0
            if resumes >= self.max_resumes:
                # counted from the record, not by counting this refused try
                await self.runs.release_run(run_id, self.executor_id)
                if await self.runs.has_event(run_id, "exhausted"):
                    return []
                await self.runs.record_event(run_id, "exhausted",
                                             f"{resumes} automatic resumes used")
                self.say(f"[runs] #{run_id} {name}: left after {resumes} automatic "
                         "resumes (a person decides what now)")
                return ["exhausted"]
            resumes = await self.runs.count_resume(run_id)
            await self.runs.record_event(
                run_id, "resumed",
                f"resuming a {failure_kind(run)} failure "
                f"(resume {resumes} of {self.max_resumes})")
            self.say(f"[runs] #{run_id} {name}: resuming "
                     f"({failure_kind(run)}; resume {resumes} of {self.max_resumes})")
            action = "resumed"
        else:
            await self.runs.record_event(run_id, "started")
            self.say(f"[runs] #{run_id} {name}: starting")
            action = "started"
        verdict = await self._drive(run_id, name, run, retry_failed=(status == "failed"))
        return [action] + await self._tally(run_id, name, run, verdict)

    # -- driving one run ---------------------------------------------------

    async def _drive(self, run_id: int, name: str, run: dict, *, retry_failed: bool):
        """Execute a claimed run to its next resting place, heartbeating
        the claim while it runs; returns the engine's verdict. Never
        raises: a failure to even build the spec is the run's failure."""
        params = run.get("params") or {}
        if self.runner is not None:
            heartbeat = asyncio.create_task(self._heartbeat(run_id))
            self._active.add(run_id)
            try:
                return await self.runner(run_id, name, params,
                                         await self.runs.get_run(run_id),
                                         retry_failed=retry_failed)
            except Exception as exc:
                logger.exception("Run %d (%s) died while executing.", run_id, name)
                await self.runs.record_event(run_id, "postponed",
                                             f"executor error: {type(exc).__name__}: {exc}")
                await self.runs.postpone(run_id, self.next_retry_at(run))
                await self.runs.release_run(run_id, self.executor_id)
                return "postponed"
            finally:
                heartbeat.cancel()
                self._active.discard(run_id)
        factory = self.workflows[name]
        try:
            spec = factory(params, await self.runs.get_run(run_id))
        except Exception as exc:
            await self.runs.set_status(run_id, "failed", blocked_reason=f"no spec: {exc}")
            await self.runs.record_event(run_id, "exhausted", f"no spec: {exc}")
            await self.runs.release_run(run_id, self.executor_id)
            return "failed"
        heartbeat = asyncio.create_task(self._heartbeat(run_id))
        self._active.add(run_id)
        try:
            return await self.engine.execute(run_id, spec, {}, retry_failed=retry_failed)
        except Exception as exc:               # the executor itself broke, not the workflow
            logger.exception("Run %d (%s) died while executing.", run_id, name)
            await self.runs.record_event(run_id, "postponed",
                                         f"executor error: {type(exc).__name__}: {exc}")
            await self.runs.postpone(run_id, self.next_retry_at(run))
            await self.runs.release_run(run_id, self.executor_id)
            return "postponed"
        finally:
            heartbeat.cancel()
            self._active.discard(run_id)

    async def _tally(self, run_id: int, name: str, run: dict, verdict) -> list:
        """Record and count what a verdict means for the run's future."""
        if verdict == "completed":
            await self.runs.record_event(run_id, "completed")
            self.say(f"[runs] #{run_id} {name}: completed")
            return ["completed"]
        fresh = await self.runs.get_run(run_id) or {}
        if verdict == "blocked":
            await self.runs.record_event(run_id, "parked", fresh.get("blocked_reason", ""))
            self.say(f"[runs] #{run_id} {name}: parked - {fresh.get('blocked_reason', '')}")
            return ["parked"]
        if verdict != "failed":
            return []
        kind = failure_kind(fresh)
        if kind == KIND_PERMANENT:
            await self.runs.record_event(run_id, "exhausted",
                                         "a permanent failure: resuming cannot help")
            self.say(f"[runs] #{run_id} {name}: permanent failure - left as it is")
            return ["exhausted"]
        if kind == KIND_HUMAN:
            return ["parked"]                  # a step parked it: named on the next pass
        await self.runs.postpone(run_id, self.next_retry_at(fresh))
        when = time.strftime("%H:%M:%S", time.localtime(self.next_retry_at(fresh)))
        await self.runs.record_event(run_id, "postponed", f"next try at {when}")
        self.say(f"[runs] #{run_id} {name}: still failing ({kind}); next try at {when}")
        return ["postponed"]

    async def _heartbeat(self, run_id: int) -> None:
        try:
            while True:
                await asyncio.sleep(self.heartbeat_interval_s)
                if not await self.runs.heartbeat(run_id, self.executor_id):
                    return                     # lost: the driver notices at its next store write
        except asyncio.CancelledError:
            pass

    def next_retry_at(self, run: dict) -> float:
        """When a run that just failed transiently may be tried again:
        exponential backoff on how often it has already been resumed."""
        resumes = run.get("resumes") or 0
        delay = min(self.backoff_base_s * (2 ** max(resumes - 1, 0)), self.backoff_cap_s)
        return self.now() + delay

    # -- observability -------------------------------------------------------

    def snapshot(self) -> dict:
        """What this supervisor has done, for a health endpoint."""
        return {
            "executor": self.executor_id,
            "since": self.started_at,
            "active": sorted(self._active),
            "counts": dict(self.counts),
            "poll_interval_s": self.poll_interval_s,
        }
