"""Long-running worker process launcher.

`run_worker_forever` is the multi-machine entry point: it builds a pool
against a shared store and polls for jobs until stopped. The same call
runs on your PC and on a VPS - whichever machine can reach the store
becomes part of the fleet.
"""

import logging

from .tools import load_tools
from .worker import WorkerPool

logger = logging.getLogger(__name__)


async def run_worker_forever(
    store,
    handlers_spec: str,
    *,
    concurrency: int = 4,
    lease_s: float = 60.0,
    heartbeat_interval_s: float = 20.0,
    reap_interval_s: float = 30.0,
    backoff_base_s: float = 5.0,
    poll_interval_s: float = 0.5,
    env: str = "",
) -> WorkerPool:
    """Build a WorkerPool from a handlers spec and run it forever.

    ``handlers_spec`` is a ``module:attribute`` string naming a
    ToolRegistry (tools with validation + per-tool concurrency) or a plain
    dict of handlers. Raises on bad specs so a misconfigured worker dies
    loudly at startup instead of idling forever.

    ``env`` is this worker's environment tag (claims jobs whose runs_on is
    empty or matching).
    """
    handlers, registry = load_tools(handlers_spec)
    logger.info(
        "Worker starting: %d handler(s) %s, concurrency=%d, env=%r - waiting for jobs",
        len(handlers), sorted(handlers), concurrency, env,
    )
    pool = WorkerPool(
        store,
        handlers=handlers,
        registry=registry,
        concurrency=concurrency,
        lease_s=lease_s,
        heartbeat_interval_s=heartbeat_interval_s,
        reap_interval_s=reap_interval_s,
        backoff_base_s=backoff_base_s,
        poll_interval_s=poll_interval_s,
        env=env,
    )
    await pool.run_forever()
    return pool
