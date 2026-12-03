"""Fleet package: job ledger and async worker pool for automation at scale."""

from .exceptions import FleetError, StoreError, UnknownJobKindError
from .jobs import (
    STATUS_DONE,
    STATUS_EXHAUSTED,
    STATUS_FAILED,
    STATUS_QUEUED,
    STATUS_RUNNING,
    TERMINAL_STATUSES,
    Job,
    JobSpec,
    retry_delay_s,
)
from .store import JobStore
from .worker import WorkerPool

__all__ = [
    "FleetError",
    "StoreError",
    "UnknownJobKindError",
    "STATUS_DONE",
    "STATUS_EXHAUSTED",
    "STATUS_FAILED",
    "STATUS_QUEUED",
    "STATUS_RUNNING",
    "TERMINAL_STATUSES",
    "Job",
    "JobSpec",
    "retry_delay_s",
    "JobStore",
    "WorkerPool",
]
