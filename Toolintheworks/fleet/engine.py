"""Workflow execution engine.

Orchestrates tools and services through declarative workflow definitions,
so individual components never coordinate a workflow themselves.

A WorkflowDefinition is an ordered list of StepSpecs. Each step's action
receives a mutable ``ctx`` dict (driver, stores, credentials) and returns
a StepResult:

    StepResult.ok()                 -> step succeeded
    StepResult.transient(error)     -> auto-retry with backoff (bounded).
                                       When the attempts run out the step is
                                       recorded as a TRANSIENT failure: the
                                       kind that may succeed later, so a
                                       supervisor may resume it
    StepResult.permanent(error)     -> fail the workflow at once; the step
                                       is recorded as a PERMANENT failure:
                                       running it again changes nothing
    StepResult.blocked(reason)      -> something outside the workflow has
                                       to happen first (typically a
                                       person): park the workflow in a
                                       BLOCKED state carrying the step's
                                       own reason; resume re-runs the step
                                       (first-class, not a dependency)

The engine persists step outcomes after every attempt through a minimal
store protocol (see app.runs.WorkflowRunStore), so runs RESUME after
crashes or restarts from the first non-success step:

- a BLOCKED step is re-evaluated fresh on resume;
- a step found still "running" had its execution cut off: it starts over
  without spending an attempt;
- a FAILED run stops at its failed step until ``execute(...,
  retry_failed=True)`` resumes it there - the steps before it keep their
  success;
- a step marked ``checkpoint`` changes state outside the run's record
  (a login, a submitted form). Its success is recorded only after
  ``ctx["checkpoint"](step)`` has put that state on durable storage, and
  before a resumed run goes on ``ctx["restore"](steps)`` puts the browser
  back into the newest saved state. So the record never claims a change
  that a crash could have lost; whatever was done on state that is gone
  is simply done again.
"""

import asyncio
import logging
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable

logger = logging.getLogger(__name__)

# why a step ended the way it did, as the store records it
KIND_OK = "ok"
KIND_TRANSIENT = "transient"
KIND_PERMANENT = "permanent"
KIND_HUMAN = "human"            # parked: something outside the workflow comes first


class StepStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCESS = "success"
    FAILED = "failed"
    BLOCKED = "blocked"


@dataclass
class StepResult:
    """NOTE: the classmethods must not shadow the field names - a
    classmethod used as a dataclass default silently makes the field
    truthy on every instance (the bug that made transient results look
    'blocked'). Fields are therefore `succeeded` / `is_blocked` /
    `is_permanent`; the success factory stays ``StepResult.ok()``."""

    succeeded: bool = True
    error: str = ""
    is_permanent: bool = False
    is_blocked: bool = False
    blocked_reason: str = ""

    @classmethod
    def ok(cls) -> "StepResult":
        return cls()

    @classmethod
    def transient(cls, error: str) -> "StepResult":
        return cls(succeeded=False, error=error)

    @classmethod
    def permanent(cls, error: str) -> "StepResult":
        return cls(succeeded=False, is_permanent=True, error=error)

    @classmethod
    def blocked(cls, reason: str) -> "StepResult":
        return cls(succeeded=False, is_blocked=True, blocked_reason=reason)

    @property
    def kind(self) -> str:
        """One of KIND_OK, KIND_TRANSIENT, KIND_PERMANENT, KIND_HUMAN."""
        if self.succeeded:
            return KIND_OK
        if self.is_blocked:
            return KIND_HUMAN
        return KIND_PERMANENT if self.is_permanent else KIND_TRANSIENT


@dataclass
class StepSpec:
    """One workflow step.

    ``action``: async (ctx: dict) -> StepResult
    ``max_attempts``: bounded retries for TRANSIENT failures (BLOCKED and
    PERMANENT outcomes park/fail immediately; a parked BLOCKED step is
    re-evaluated fresh on resume).
    ``checkpoint``: this step changes state outside the run's record. Its
    success is recorded only after ``ctx["checkpoint"]`` saved that state
    (when the ctx offers one).
    """

    name: str
    action: Callable
    max_attempts: int = 3
    backoff_s: float = 2.0
    checkpoint: bool = False


@dataclass
class WorkflowSpec:
    """A declarative, ordered workflow definition."""

    name: str
    steps: list[StepSpec] = field(default_factory=list)

    def step(self, name: str) -> StepSpec | None:
        return next((s for s in self.steps if s.name == name), None)


class WorkflowState:
    QUEUED = "queued"            # waiting for a supervisor to start it
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    BLOCKED = "blocked"


def blocking_step(run: dict) -> tuple[str, dict] | None:
    """The step a run stopped at - its parked or its failed step - as
    ``(name, record)``, or None when nothing stopped it."""
    for name, st in (run.get("steps") or {}).items():
        if st.get("status") in (StepStatus.FAILED, StepStatus.BLOCKED):
            return name, st
    return None


def failure_kind(run: dict) -> str | None:
    """Why a run that did not complete stopped: KIND_HUMAN when it is
    parked, KIND_TRANSIENT or KIND_PERMANENT when a step failed (an older
    record without a kind reads as transient), None otherwise."""
    status = run.get("status")
    if status == WorkflowState.BLOCKED:
        return KIND_HUMAN
    if status != WorkflowState.FAILED:
        return None
    stopped = blocking_step(run)
    if stopped is None:
        return KIND_PERMANENT            # failed outside any step: not ours to retry
    return stopped[1].get("kind") or KIND_TRANSIENT


class WorkflowEngine:
    """Executes WorkflowSpecs against a workflow-run store, resuming runs
    from their first non-success step. Storage-agnostic: the store needs
    create_run / get_run / set_step / set_steps / set_status."""

    def __init__(self, store, scan_limit: int = 200):
        self.store = store
        self.scan_limit = scan_limit

    async def execute(self, run_id: int, spec: WorkflowSpec, ctx: dict,
                      *, retry_failed: bool = False) -> str:
        run = await self.store.get_run(run_id)
        if run is None:
            raise ValueError(f"workflow run {run_id} not found")
        steps = run.get("steps", {})
        status = run.get("status")

        for st in steps.values():
            if st.get("status") in ("running", StepStatus.BLOCKED):
                # parked, or cut off mid-execution: it is evaluated afresh
                st.update(status="pending", attempts=0)
            elif retry_failed and st.get("status") == StepStatus.FAILED:
                # a FAILED run resumes at its failed step, with fresh
                # attempts; the steps before it keep their success. Opt-in:
                # a failure is a decision to stop until someone goes on.
                st.update(status="pending", attempts=0)

        if status != WorkflowState.COMPLETED:
            await self._put_state_back(run_id, spec, steps, ctx)

        await self.store.set_steps(run_id, steps)
        if status in (WorkflowState.QUEUED, WorkflowState.BLOCKED) or (
                retry_failed and status == WorkflowState.FAILED):
            await self.store.set_status(run_id, WorkflowState.RUNNING)

        for step in spec.steps:
            st = steps.get(step.name, {})
            if st.get("status") == StepStatus.SUCCESS:
                continue
            if st.get("status") == StepStatus.FAILED:
                await self.store.set_status(
                    run_id, WorkflowState.FAILED, current_step=step.name,
                    blocked_reason=st.get("error", ""),
                )
                return WorkflowState.FAILED

            outcome = await self._run_step(run_id, step, ctx, st.get("attempts", 0))
            if outcome == "blocked":
                # the run carries the step's own reason, whatever it is
                stored = (await self.store.get_run(run_id)) or {}
                reason = stored.get("steps", {}).get(step.name, {}).get("error") or "blocked"
                await self.store.set_status(
                    run_id, WorkflowState.BLOCKED, current_step=step.name,
                    blocked_reason=reason,
                )
                return WorkflowState.BLOCKED
            if outcome == "failed":
                await self.store.set_status(
                    run_id, WorkflowState.FAILED, current_step=step.name
                )
                return WorkflowState.FAILED

        await self.store.set_status(run_id, WorkflowState.COMPLETED)
        return WorkflowState.COMPLETED

    async def _put_state_back(self, run_id: int, spec: WorkflowSpec, steps: dict,
                              ctx: dict) -> None:
        """Put the browser back into the newest saved state before a run
        goes on, and take the record back to it.

        ``ctx["restore"](kept)`` gets the state-changing steps the record
        calls successful (in order) and returns the one whose state it
        put back - the newest it could, or None if it could not put any
        back. Whatever was recorded after that step was done on state that
        may be gone, so those steps are done again (each checks what
        already holds before it acts).
        """
        kept = [step.name for step in spec.steps
                if step.checkpoint and steps.get(step.name, {}).get("status") == StepStatus.SUCCESS]
        restore = ctx.get("restore")
        if not kept or restore is None:
            return
        saved = await restore(kept)
        if saved not in kept:
            saved = None
        names = [step.name for step in spec.steps]
        first = (min(names.index(name) for name in kept) if saved is None
                 else names.index(saved) + 1)
        back_to = "the start" if saved is None else f"the state after {saved!r}"
        again = []
        for step in spec.steps[first:]:
            if steps.get(step.name, {}).get("status") == StepStatus.SUCCESS:
                steps[step.name].update(status="pending", attempts=0,
                                        error=f"done again: the browser is back at {back_to}")
                again.append(step.name)
        if again:
            logger.info("Run %d: the browser is back at %s; done again: %s",
                        run_id, back_to, ", ".join(again))

    async def _run_step(self, run_id: int, step: StepSpec, ctx: dict,
                        attempts: int) -> str:
        """Run one step with bounded transient retries.

        Returns "success", "blocked" or "failed".
        """
        attempt = attempts
        while True:
            attempt += 1
            await self.store.set_step(run_id, step.name, StepStatus.RUNNING, attempt)
            logger.info("Step %s: running (attempt %d)", step.name, attempt)
            try:
                result = await step.action(ctx)
                checkpoint = ctx.get("checkpoint")
                if result.succeeded and step.checkpoint and checkpoint is not None:
                    try:
                        await checkpoint(step.name)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        # the step worked; its success is only recorded once
                        # its state is safe, so the step is done again
                        result = StepResult.transient(
                            f"the step worked but the state it changed could not be saved "
                            f"({type(exc).__name__}: {exc})")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                result = StepResult.transient(f"{type(exc).__name__}: {exc}")

            if result.succeeded:
                await self.store.set_step(run_id, step.name, StepStatus.SUCCESS,
                                          attempt)
                logger.info("Step %s: ok", step.name)
                return "success"

            if result.is_blocked:
                await self.store.set_step(
                    run_id, step.name, StepStatus.BLOCKED, attempt,
                    error=result.blocked_reason, kind=result.kind,
                )
                logger.warning("Step %s: blocked (%s)", step.name,
                               result.blocked_reason)
                return "blocked"

            if result.is_permanent or attempt >= step.max_attempts:
                await self.store.set_step(
                    run_id, step.name, StepStatus.FAILED, attempt,
                    error=result.error, kind=result.kind,
                )
                logger.error("Step %s: failed, %s (%s)", step.name, result.kind,
                             result.error)
                return "failed"

            delay = step.backoff_s * attempt
            logger.warning("Step %s attempt %d failed (%s); retry in %.1fs",
                           step.name, attempt, result.error, delay)
            await self.store.set_step(run_id, step.name, StepStatus.PENDING, attempt,
                                      error=result.error, kind=result.kind)
            await asyncio.sleep(delay)
