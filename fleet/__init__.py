"""Fleet package: job ledger, worker pool, and proxy management."""

from .exceptions import FleetError, NoProxyAvailableError, StoreError, UnknownJobKindError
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
from .browser_pool import BrowserPool
from .identities import Identity, IdentityRegistry
from .proxies import ProxyEntry, ProxyPool, as_playwright
from .redis_store import RedisJobStore
from .store import JobStore
from .tools import Tool, ToolRegistry, load_tools
from .worker import WorkerPool

__all__ = [
    "FleetError",
    "BrowserPool",
    "NoProxyAvailableError",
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
    "RedisJobStore",
    "WorkerPool",
    "ProxyEntry",
    "ProxyPool",
    "as_playwright",
    "Identity",
    "IdentityRegistry",
    "Tool",
    "ToolRegistry",
    "load_tools",
]
