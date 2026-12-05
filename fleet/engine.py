"""Workflow execution engine.

Orchestrates tools and services through declarative workflow definitions,
so individual components never coordinate a workflow themselves.

A WorkflowDefinition is an ordered list of StepSpecs. Each step's action
receives a mutable ``ctx`` dict (driver, stores, credentials) and returns
a StepResult:

    StepResult.ok()                 -> step succeeded
    StepResult.transient(error)     -> auto-retry with backoff (bounded)
    StepResult.permanent(error)     -> fail the workflow immediately
    StepResult.blocked(reason)      -> something outside the workflow has
                                       to happen first (typically a
                                       person): park the workflow in a
                                       BLOCKED state carrying the step's
                                       own reason; resume re-runs the step
                                       (first-class, not a dependency)

The engine persists step outcomes after every attempt through a minimal
store protocol (see app.runs.WorkflowRunStore), so runs RESUME after
crashes or restarts from the first non-success step. Blocked steps are
re-evaluated fresh on resume. A FAILED run stops at its failed step until
``execute(..., retry_failed=True)`` resumes it there - the steps before
it keep their success.
"""

import asyncio
import logging
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable

logger = logging.getLogger(__name__)


class StepStatus(str, Enum):
    PENDING = "pending"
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


@dataclass
class StepSpec:
    """One workflow step.

    ``action``: async (ctx: dict) -> StepResult
    ``max_attempts``: bounded retries for TRANSIENT failures (BLOCKED and
    PERMANENT outcomes park/fail immediately; a parked BLOCKED step is
    re-evaluated fresh on resume).
    """

    name: str
    action: Callable
    max_attempts: int = 3
    backoff_s: float = 2.0


@dataclass
class WorkflowSpec:
    """A declarative, ordered workflow definition."""

    name: str
    steps: list[StepSpec] = field(default_factory=list)

    def step(self, name: str) -> StepSpec | None:
        return next((s for s in self.steps if s.name == name), None)


class WorkflowState:
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    BLOCKED = "blocked"


class WorkflowEngine:
    """Executes WorkflowSpecs against a workflow-run store, resuming runs
    from their first non-success step. Storage-agnostic: the store only
    needs create_run / get_run / set_step / set_status."""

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

        # a resumed BLOCKED step is re-evaluated fresh (the external
        # condition may have been resolved while parked)
        for name, st in steps.items():
            if st.get("status") == "blocked":
                st["status"] = "pending"
                st["attempts"] = 0
        if retry_failed:
            # a FAILED run resumes at its failed step, with fresh attempts;
            # the steps before it keep their success. Opt-in: a failure is
            # a decision to stop until someone decides to go on.
            for st in steps.values():
                if st.get("status") == StepStatus.FAILED:
                    st["status"] = "pending"
                    st["attempts"] = 0
        await self.store.set_steps(run_id, steps)
        if status == WorkflowState.BLOCKED or (retry_failed and status == WorkflowState.FAILED):
            await self.store.set_status(run_id, WorkflowState.RUNNING)

        for idx, step in enumerate(spec.steps):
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

    async def _run_step(self, run_id: int, step: StepSpec, ctx: dict,
                        attempts: int) -> str:
        """Run one step with bounded transient retries.

        Returns "success", "blocked" or "failed".
        """
        attempt = attempts
        while True:
            attempt += 1
            await self.store.set_step(run_id, step.name, "running", attempt)
            logger.info("Step %s: running (attempt %d)", step.name, attempt)
            try:
                result = await step.action(ctx)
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
                    error=result.blocked_reason,
                )
                logger.warning("Step %s: blocked (%s)", step.name,
                               result.blocked_reason)
                return "blocked"

            if result.is_permanent:
                await self.store.set_step(
                    run_id, step.name, StepStatus.FAILED, attempt,
                    error=result.error,
                )
                logger.error("Step %s: failed (%s)", step.name, result.error)
                return "failed"

            if attempt >= step.max_attempts:
                await self.store.set_step(
                    run_id, step.name, StepStatus.FAILED, attempt,
                    error=result.error,
                )
                return "failed"

            delay = step.backoff_s * attempt
            logger.warning("Step %s attempt %d failed (%s); retry in %.1fs",
                           step.name, attempt, result.error, delay)
            await self.store.set_step(run_id, step.name, StepStatus.PENDING, attempt,
                                      error=result.error)
            await asyncio.sleep(delay)
