"""Job model and policies.

A Job is one unit of automation work (e.g. "log in account X", "check page
Y"). The fleet runs jobs through handler functions registered per ``kind``.
The state machine:

    queued -> running -> done
                     |-> queued (failed attempt, retries remain, after delay)
                     |-> exhausted (failed attempt, no retries remain)
                     |-> failed (permanent: unknown kind, bad payload)

Jobs are created from :class:`JobSpec` values, which carry the per-job
policy: how many attempts are allowed and how long one attempt may run.
"""

from dataclasses import dataclass, field
import json
import time

STATUS_QUEUED = "queued"
STATUS_RUNNING = "running"
STATUS_DONE = "done"
STATUS_EXHAUSTED = "exhausted"
STATUS_FAILED = "failed"

TERMINAL_STATUSES = (STATUS_DONE, STATUS_EXHAUSTED, STATUS_FAILED)


@dataclass(frozen=True)
class JobSpec:
    """Definition of a job to enqueue: kind, payload, and policy.

    ``runs_on`` routes the job to a specific worker environment (e.g.
    ``"vps"`` or ``"local-chrome"``). Empty means any worker may claim it.
    """

    kind: str
    payload: dict = field(default_factory=dict)
    max_attempts: int = 3
    timeout_s: float = 60.0
    runs_on: str = ""

    def __post_init__(self):
        if not self.kind:
            raise ValueError("JobSpec.kind must not be empty.")
        if self.max_attempts < 1:
            raise ValueError(f"max_attempts must be >= 1, got {self.max_attempts}.")
        if self.timeout_s <= 0:
            raise ValueError(f"timeout_s must be positive, got {self.timeout_s}.")


@dataclass
class Job:
    """A claimed job instance with its live state."""

    id: int
    kind: str
    payload: dict
    status: str
    attempts: int
    max_attempts: int
    timeout_s: float
    fence: str = ""  # per-claim ownership token (lease fencing)

    @property
    def payload_dict(self) -> dict:
        return self.payload if isinstance(self.payload, dict) else json.loads(self.payload)


def retry_delay_s(attempt: int, base_backoff_s: float) -> float:
    """Exponential backoff after failed attempt ``attempt`` (1-based)."""
    if base_backoff_s <= 0:
        return 0.0
    return base_backoff_s * (2 ** (attempt - 1))


def now() -> float:
    return time.time()
