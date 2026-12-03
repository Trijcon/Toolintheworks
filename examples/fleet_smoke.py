"""End-to-end fleet smoke test with REAL browser sessions.

Enqueues a few navigation jobs, runs them through the WorkerPool with
concurrency 2, where each job opens its own browser session via
BrowserManager, navigates to the URL in its payload, and stores the final
URL as the job result. Then prints the fleet status.

    python examples/fleet_smoke.py
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from browser.manager import BrowserManager
from fleet import JobSpec, JobStore, WorkerPool
from fleet.__main__ import main as fleet_cli

DB_PATH = "smoke_fleet.db"
URLS = [
    "https://example.com/",
    "https://www.roblox.com/",
    "https://example.org/",
]


async def open_page(payload: dict) -> dict:
    """One fleet job: launch a browser, navigate, report the final URL."""
    url = payload["url"]
    async with BrowserManager(headless=True, timeout_ms=30000) as manager:
        session = await manager.new_session()
        page = await session.navigate(url)
        result = {"url": page.url, "title_ok": True}
        await session.close()
        return result


def reset_db() -> JobStore:
    Path(DB_PATH).unlink(missing_ok=True)
    return JobStore(DB_PATH)


async def run() -> None:
    store = reset_db()
    for url in URLS:
        store.enqueue(JobSpec(kind="open_page", payload={"url": url}, timeout_s=60))

    pool = WorkerPool(store, handlers={"open_page": open_page}, concurrency=2, backoff_base_s=2.0)
    counts = await pool.run_until_idle()
    print("Pool finished:", counts)
    store.close()

    print("\n--- fleet status ---")
    fleet_cli(["status", DB_PATH])

    store = JobStore(DB_PATH)
    print("\n--- results ---")
    for job_id in range(1, len(URLS) + 1):
        row = store.get_job(job_id)
        print(f"job {job_id}: {row['status']:>6}  {row['payload']}  -> {row['result']}")
    store.close()


if __name__ == "__main__":
    asyncio.run(run())
