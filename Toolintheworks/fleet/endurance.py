"""The endurance harness: schedule work and watch the service carry it.

``python -m fleet endurance --hours 24 --every-s 300 --work /var/lib/titw``
runs the workflow service (scheduler + recovery supervisor + the
acceptance runner on the bundled local test site) for as long as asked,
starting one workflow every ``--every-s``. A watchdog stops everything at
the deadline; the harness then reads the run store and reports:

- runs by outcome, attempts and completion rate;
- recovery: how many runs needed it, how many came home;
- execution times (mean and longest), recovery latency (interrupt ->
  back home), and duplicate executions (a run taken up twice);
- human interventions (parked runs are named; the harness never helps);
- the process's memory, sampled every minute, first to last;
- failure classifications (transient / permanent / human).

The 24-hour number belongs on the VPS (the same command, no changes);
locally a short run proves the harness and gives the shape of the
report.
"""

import argparse
import asyncio
import json
import statistics
import sys
import time
from pathlib import Path

from fleet.service import (
    ServiceConfig,
    WorkflowService,
    acceptance_runner,
    write_starter_config,
)


def rss_bytes() -> int:
    """This process's memory, without dependencies (Windows: GetProcessMemoryInfo)."""
    if sys.platform == "win32":
        import ctypes

        class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
            _fields_ = [("cb", ctypes.c_ulong), ("PageFaultCount", ctypes.c_ulong),
                        ("PeakWorkingSetSize", ctypes.c_size_t),
                        ("WorkingSetSize", ctypes.c_size_t),
                        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                        ("PagefileUsage", ctypes.c_size_t),
                        ("PeakPagefileUsage", ctypes.c_size_t)]

        counters = _PROCESS_MEMORY_COUNTERS()
        counters.cb = ctypes.sizeof(_PROCESS_MEMORY_COUNTERS)
        k32 = ctypes.windll.kernel32
        k32.GetCurrentProcess.restype = ctypes.c_void_p   # a pseudo-handle
        handle = k32.GetCurrentProcess()
        getter = getattr(k32, "K32GetProcessMemoryInfo", None)
        if getter is None:
            getter = ctypes.windll.psapi.GetProcessMemoryInfo
        getter.argtypes = (ctypes.c_void_p,
                           ctypes.POINTER(_PROCESS_MEMORY_COUNTERS), ctypes.c_ulong)
        getter.restype = ctypes.c_int
        if getter(handle, ctypes.byref(counters), counters.cb):
            return int(counters.WorkingSetSize)
        return 0
    for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
        if line.startswith("VmRSS:"):
            return int(line.split()[1]) * 1024
    return 0


def service_config(work: Path, every_s: float) -> ServiceConfig:
    return ServiceConfig(
        db=str(work / "app.db"), profiles=str(work / "profiles"),
        poll_interval_s=0.5, concurrency=2, lease_s=30.0,
        heartbeat_interval_s=5.0, backoff_base_s=2.0, backoff_cap_s=60.0,
        health_interval_s=60.0,
        schedules=[{"name": "endurance", "workflow": "acceptance",
                    "every_s": every_s, "params": {}}])


async def _schedule_params_refresh(service, site_url, run_no: int, every_s: float):
    """Each endurance run gets its own username (a fresh account every
    time), written straight into the schedule before it comes due."""
    await service.runs.ensure_schedules([{
        "name": "endurance", "workflow": "acceptance", "every_s": every_s,
        "params": {"base_url": site_url, "username": f"endurance-{run_no}",
                   "password": "Endurance-Pass1!", "profile": "endurance"}}])


async def run_endurance(work: Path, hours: float, every_s: float, say) -> dict:
    from browser.testsite import LocalTestSite

    work.mkdir(parents=True, exist_ok=True)
    started = time.time()
    deadline = started + hours * 3600.0
    config = service_config(work, every_s)

    with LocalTestSite(login_min_age_s=1.0) as site:
        service = WorkflowService(config, say=say)
        runner = acceptance_runner(service, work / "profiles")
        service.workflows["acceptance"] = runner

        async def watchdog():
            while time.time() < deadline:
                await asyncio.sleep(min(5.0, max(deadline - time.time(), 0.5)))
                say(f"[endurance] {int(time.time() - started) // 60} min, "
                    f"rss {rss_bytes() // (1024 * 1024)} MiB, "
                    f"{service.health()['runs']}")
            service.stop()

        # every interval a NEW account: the schedule's params are refreshed
        # just before each due time, so runs do not share one account
        async def refresh_params():
            n = 0
            while not service.supervisor._stopped.is_set():
                n += 1
                await _schedule_params_refresh(service, site.base_url, n, every_s)
                try:
                    await asyncio.wait_for(service._stopped.wait(), every_s)
                except asyncio.TimeoutError:
                    pass

        samples: list = []

        def sample():
            samples.append({"t": round(time.time() - started, 1),
                            "rss_mib": round(rss_bytes() / (1024 * 1024), 1)})

        await service.runs.ensure_schedules([{
            "name": "endurance", "workflow": "acceptance", "every_s": every_s,
            "params": {"base_url": site.base_url, "username": "endurance-0",
                       "password": "Endurance-Pass1!", "profile": "endurance"}}])
        sampler = asyncio.create_task(_sample_loop(sample, service))
        refresher = asyncio.create_task(refresh_params())
        watchdog_task = asyncio.create_task(watchdog())
        await service.run_until_stopped()
        for task in (sampler, refresher, watchdog_task):
            task.cancel()
    report = _report(work, hours, samples, say)
    return report


async def _sample_loop(sample, service):
    try:
        while True:
            sample()
            await asyncio.sleep(60.0)
    except asyncio.CancelledError:
        sample()
        raise


def _report(work: Path, hours: float, samples: list, say) -> dict:
    from app.database import connect
    from app.runs import WorkflowRunStore

    runs = WorkflowRunStore(connect(str(work / "app.db")))
    all_runs = [r for r in runs._conn.execute(
        "SELECT * FROM workflow_runs").fetchall()]
    by_status: dict = {}
    for row in all_runs:
        by_status[row["status"]] = by_status.get(row["status"], 0) + 1
    details, latencies, durations = [], [], []
    duplicates, interventions, classifications = 0, 0, {}
    for row in all_runs:
        events = [dict(e) for e in runs._conn.execute(
            "SELECT * FROM run_events WHERE run_id = ? ORDER BY id",
            (row["id"],)).fetchall()]
        kinds = [e["kind"] for e in events]
        started_at = next((e["at"] for e in events if e["kind"] == "started"), None)
        finished_at = row["finished_at"]
        if started_at and finished_at:
            durations.append(round(finished_at - started_at, 2))
        if kinds.count("started") + kinds.count("requeued") > 1:
            duplicates += 1
        if "parked" in kinds:
            interventions += 1
        if "postponed" in kinds or "requeued" in kinds:
            resumed_at = next((e["at"] for e in events
                               if e["kind"] in ("resumed", "requeued")
                               and e["at"] > (started_at or 0)), None)
            if resumed_at and finished_at:
                latencies.append(round(finished_at - resumed_at, 2))
        if row["status"] == "failed":
            steps = json.loads(row["steps"])
            kinds_of = [st.get("kind") for st in steps.values() if st.get("kind")]
            for kind in kinds_of:
                classifications[kind] = classifications.get(kind, 0) + 1
        details.append({"run_id": row["id"], "status": row["status"],
                        "resumes": row["resumes"], "events": len(kinds)})
    report = {
        "hours": hours,
        "runs": len(all_runs),
        "by_status": by_status,
        "completion_rate": (round(by_status.get("completed", 0) / len(all_runs), 3)
                            if all_runs else None),
        "duration_s": {"mean": round(statistics.mean(durations), 2) if durations else None,
                       "max": max(durations) if durations else None},
        "recovery": {"needed": sum(1 for row in all_runs if row["resumes"]),
                     "latency_s": {
                "mean": round(statistics.mean(latencies), 2) if latencies else None,
                "max": max(latencies) if latencies else None}},
        "duplicates": duplicates,
        "human_interventions": interventions,
        "classifications": classifications,
        "rss_mib": {"first": samples[0]["rss_mib"] if samples else None,
                    "last": samples[-1]["rss_mib"] if samples else None},
        "samples": samples,
    }
    (work / "endurance-report.json").write_text(
        json.dumps(report, indent=2), encoding="utf-8")
    say("[endurance] report: " + json.dumps(
        {k: v for k, v in report.items() if k != "samples"}))
    runs._conn.close()
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="fleet endurance",
        description="Run the workflow service on a schedule and measure it.")
    parser.add_argument("--hours", type=float, default=24.0)
    parser.add_argument("--every-s", type=float, default=300.0,
                        help="One workflow run started every this many seconds.")
    parser.add_argument("--minutes", type=float, default=None,
                        help="Convenience for short runs (overrides --hours).")
    parser.add_argument("--work", default="endurance",
                        help="Directory for the database and profiles.")
    args = parser.parse_args(argv)

    hours = (args.minutes / 60.0) if args.minutes is not None else args.hours
    try:
        report = asyncio.run(run_endurance(
            Path(args.work), hours, args.every_s,
            say=lambda line: print(line, flush=True)))
    except KeyboardInterrupt:
        print("\n[endurance] stopped early; partial-report.json holds nothing - "
              "the run store has everything.")
        return 1
    print(f"\n[endurance] {report['runs']} runs in {hours}h; report: "
          f"{Path(args.work) / 'endurance-report.json'}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
