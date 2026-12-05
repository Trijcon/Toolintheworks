"""The workflow service: one process that keeps the work going.

Everything the autonomy work built runs here together, on one event loop,
against one SQLite database:

- the **scheduler** (the run store's schedules): every interval a run is
  queued, so there is always work without anyone at a keyboard;
- the **recovery supervisor**: starts queued runs, resumes recoverable
  failures with backoff, parks human gates, takes over runs whose
  executor died;
- the **session manager**: keeps the browser profiles healthy on its own
  schedule (off by default; enable it in the configuration);
- the **workflow runners**: the callables the supervisor hands runs to.
  :func:`acceptance_runner` is the shipped one; a deployment registers
  its own.

``python -m fleet service --init`` writes a starter configuration;
``python -m fleet service --config service.toml`` runs until stopped
(Ctrl+C or SIGTERM: the loops wind down and the database closes
cleanly). Health is printed as one line per interval and written to
``health.json`` next to the database, so an external monitor (or
systemd) can watch it without talking to the process.
"""

import asyncio
import json
import logging
import os
import signal
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from app.database import connect
from app.runs import WorkflowRunStore
from fleet.supervisor import RecoverySupervisor

logger = logging.getLogger(__name__)

STARTER_CONFIG = """# The workflow service: scheduler + recovery supervisor (+ session manager).
# Created by: python -m fleet service --init
# Run with:   python -m fleet service --config service.toml
# (inside tmux on a server, or as the systemd unit in deploy/)

[storage]
db = "app.db"                  # runs, schedules, events (SQLite, WAL)
profiles = "profiles"          # the acceptance runner's browser profiles

# How the recovery supervisor behaves.
[supervisor]
poll_interval_s = 2.0          # one look at every open run per tick
concurrency = 2                # runs executed at once
lease_s = 120.0                # a run's claim is stale after this long
max_resumes = 8                # automatic resumes before a run is left for a person
backoff_base_s = 5.0           # first retry delay (doubles each time)...
backoff_cap_s = 300.0          # ...capped here
heartbeat_interval_s = 15.0    # how often a run's claim is renewed
health_interval_s = 60.0       # one health line and health.json per tick

# Browser profile maintenance (the session manager). Off by default.
[sessions]
manage = false
# config = "sessions.toml"     # the session manager's own configuration

# Work that starts itself. One [[schedules]] block per workflow.
[[schedules]]
name = "nightly-acceptance"
workflow = "acceptance"        # must be a runner the service knows
every_s = 86400                # one run per day; a missed interval queues ONE run
[schedules.params]
# anything the runner reads (for the acceptance runner: username,
# password, profile, base_url)
username = "someone"
password = "change-me"
profile = "main"
base_url = "http://127.0.0.1:8000"
"""


@dataclass
class ServiceConfig:
    db: str = "app.db"
    profiles: str = "profiles"        # the acceptance runner's profile root
    poll_interval_s: float = 2.0
    concurrency: int = 2
    lease_s: float = 120.0
    max_resumes: int = 8
    backoff_base_s: float = 5.0
    backoff_cap_s: float = 300.0
    heartbeat_interval_s: float = 15.0
    health_interval_s: float = 60.0
    sessions_manage: bool = False
    sessions_config: str | None = None
    schedules: list = field(default_factory=list)

    @classmethod
    def from_file(cls, path) -> "ServiceConfig":
        """Read the service configuration; every mistake is named."""
        try:
            with open(path, "rb") as handle:
                data = tomllib.load(handle)
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise ValueError(f"Cannot read the service configuration {path}: {exc}") from exc
        unknown = sorted(set(data) - {"storage", "supervisor", "sessions", "schedules"})
        if unknown:
            raise ValueError(f"Unknown section(s) in {path}: {', '.join(unknown)}.")
        cfg = cls()
        storage = data.get("storage") or {}
        extra = sorted(set(storage) - {"db", "profiles"})
        if extra:
            raise ValueError(f"Unknown [storage] setting(s): {', '.join(extra)}.")
        cfg.db = storage.get("db", cfg.db)
        cfg.profiles = storage.get("profiles", cfg.profiles)
        sup = data.get("supervisor") or {}
        known = {"poll_interval_s", "concurrency", "lease_s", "max_resumes",
                 "backoff_base_s", "backoff_cap_s", "heartbeat_interval_s",
                 "health_interval_s"}
        unknown = sorted(set(sup) - known)
        if unknown:
            raise ValueError(f"Unknown [supervisor] setting(s): {', '.join(unknown)}.")
        for key in known & set(sup):
            setattr(cfg, key, float(sup[key]) if key.endswith("_s") else int(sup[key]))
        if cfg.concurrency < 1:
            raise ValueError("supervisor.concurrency must be at least 1.")
        sessions = data.get("sessions") or {}
        unknown = sorted(set(sessions) - {"manage", "config"})
        if unknown:
            raise ValueError(f"Unknown [sessions] setting(s): {', '.join(unknown)}.")
        cfg.sessions_manage = bool(sessions.get("manage", False))
        cfg.sessions_config = sessions.get("config")
        for schedule in data.get("schedules", []):
            unknown = sorted(set(schedule) - {"name", "workflow", "every_s", "params"})
            if unknown:
                raise ValueError(f"Unknown [[schedules]] key(s): {', '.join(unknown)}.")
            for key in ("name", "workflow", "every_s"):
                if key not in schedule:
                    raise ValueError(f"A [[schedules]] block needs {key}.")
            cfg.schedules.append(schedule)
        return cfg


def write_starter_config(path) -> None:
    target = Path(path)
    if target.exists():
        raise FileExistsError(f"{target} already exists.")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(STARTER_CONFIG, encoding="utf-8")


def acceptance_runner(service: "WorkflowService", profiles_root):
    """The shipped runner: the local account flow (real browsers, the
    bundled test site). The run's params carry ``username``,
    ``password``, ``profile`` and ``base_url``; the login is a
    checkpoint, so an interrupted run resumes from saved state."""
    from browser.acceptance import build_account_workflow, run_account_workflow

    async def runner(run_id, name, params, run, *, retry_failed=False):
        if name != "acceptance":
            raise ValueError(f"no runner for workflow {name!r}")
        with ProfileStore(profiles_root) as profiles:
            if params.get("profile"):
                from browser.exceptions import UnknownProfileError

                try:                       # autonomous provisioning: a schedule
                    profiles.get(params["profile"])   # may name a profile the
                except UnknownProfileError:       # store has never seen
                    profiles.create(params["profile"])
            measured = await run_account_workflow(
                profiles, run_store=service.runs, base_url=params["base_url"],
                username=params["username"], password=params["password"],
                profile=params.get("profile"), resume_run_id=run_id,
                retry_failed=retry_failed,
                spec_factory=lambda: build_account_workflow(checkpoint=True))
            return measured["status"]

    return runner


class WorkflowService:
    """Owns the store, the supervisor, the session manager and the loops."""

    def __init__(self, config: ServiceConfig, *, workflows: dict | None = None,
                 session_manager=None, say=None, now=time.time):
        self.config = config
        self.conn = connect(config.db)
        self.runs = WorkflowRunStore(self.conn)
        self.say = say or (lambda line: None)
        self.now = now
        self.started_at = self.now()
        self.workflows = dict(workflows or {})
        self.session_manager = session_manager
        self._sessions_next = 0.0
        self._session_manager_rounds = 0
        self._stopped = asyncio.Event()
        self._tasks: list[asyncio.Task] = []
        self.supervisor = RecoverySupervisor(
            self.runs,
            workflows={},                      # the runner replaces engine execution
            runner=self._run_one,
            poll_interval_s=config.poll_interval_s,
            concurrency=config.concurrency,
            lease_s=config.lease_s,
            max_resumes=config.max_resumes,
            backoff_base_s=config.backoff_base_s,
            backoff_cap_s=config.backoff_cap_s,
            heartbeat_interval_s=config.heartbeat_interval_s,
            executor_id=f"service-{os.getpid()}",
            say=self.say,
            now=now,
            tick=self._tick,
        )

    # -- the loops --------------------------------------------------------------

    async def run_until_stopped(self) -> None:
        """Run every loop until :meth:`stop` (or a signal the CLI caught)."""
        if self.config.schedules:
            names = await self.runs.ensure_schedules([
                {"name": s["name"], "workflow": s["workflow"],
                 "every_s": s["every_s"], "params": s.get("params") or {}}
                for s in self.config.schedules])
            self.say(f"[service] schedules: {', '.join(names)}")
        self._stopped.clear()
        self._tasks = [asyncio.create_task(self.supervisor.run_forever())]
        if self.session_manager is not None:
            self._tasks.append(asyncio.create_task(self._sessions_loop()))
        self._tasks.append(asyncio.create_task(self._health_loop()))
        try:
            await asyncio.gather(*self._tasks)
        except asyncio.CancelledError:
            pass

    def stop(self) -> None:
        """Wind every loop down; in-flight runs finish first."""
        self._stopped.set()
        self.supervisor.stop()

    async def _tick(self) -> None:
        """Before each supervisor pass: queue the due schedules."""
        started = await self.runs.due_schedules(self.now())
        for entry in started:
            self.say(f"[service] schedule {entry['schedule']}: queued run "
                     f"#{entry['run_id']}")

    async def _sessions_loop(self) -> None:
        """The session manager's rounds, on its own interval."""
        interval = self.session_manager.config.poll_interval_s
        while not self._stopped.is_set():
            if self.now() >= self._sessions_next:
                try:
                    results = await self.session_manager.run_once(trigger="schedule")
                    self._session_manager_rounds += len(results)
                    self._sessions_next = self.now() + interval
                except asyncio.CancelledError:
                    return
                except Exception:
                    logger.exception("Session manager round failed; the next one "
                                     "runs as scheduled.")
            try:
                await asyncio.wait_for(self._stopped.wait(), 1.0)
            except asyncio.TimeoutError:
                pass

    async def _health_loop(self) -> None:
        """One health line per interval, and health.json for monitors."""
        path = Path(self.config.db).parent / "health.json"
        while not self._stopped.is_set():
            health = self.health()
            self.say("[service] health: " + json.dumps(health["runs"]))
            try:
                path.write_text(json.dumps(health, indent=2), encoding="utf-8")
            except OSError as exc:
                logger.warning("Could not write health.json: %s", exc)
            try:
                await asyncio.wait_for(self._stopped.wait(),
                                       self.config.health_interval_s)
            except asyncio.TimeoutError:
                pass

    async def _run_one(self, run_id: int, name: str, params: dict, run: dict,
                       *, retry_failed: bool) -> str:
        runner = self.workflows.get(name)
        if runner is None:
            raise ValueError(f"no runner for workflow {name!r}")
        return await runner(run_id, name, params, run, retry_failed=retry_failed)

    # -- observability ------------------------------------------------------------

    def health(self) -> dict:
        """What the service is doing, for a person or a monitor."""
        rows = self.conn.execute(
            "SELECT status, COUNT(*) AS n FROM workflow_runs GROUP BY status").fetchall()
        return {
            "since": self.started_at,
            "uptime_s": round(self.now() - self.started_at, 1),
            "supervisor": self.supervisor.snapshot(),
            "schedules": self.runs.schedules(),
            "session_manager": ({"rounds": self._session_manager_rounds}
                                if self.session_manager is not None else None),
            "runs": {row["status"]: row["n"] for row in rows},
        }

    def close(self) -> None:
        self.conn.close()


def main(argv: list[str] | None = None) -> int:
    import sys

    parser = argparse.ArgumentParser(
        prog="fleet service", description="The workflow service.")
    parser.add_argument("--config", default="service.toml")
    parser.add_argument("--init", action="store_true",
                        help="Write the starter configuration and exit.")
    parser.add_argument("--once", action="store_true",
                        help="One supervisor pass, then exit.")
    args = parser.parse_args(argv)

    if args.init:
        try:
            write_starter_config(args.config)
        except FileExistsError:
            print(f"fleet service: {args.config} already exists.", file=sys.stderr)
            return 1
        print(f"Starter configuration written: {args.config}\n"
              f"Edit it, then: python -m fleet service --config {args.config}")
        return 0

    setup_console_logging()
    try:
        config = ServiceConfig.from_file(args.config)
    except ValueError as exc:
        print(f"fleet service: {exc}", file=sys.stderr)
        return 2

    session_manager = None
    if config.sessions_manage:
        from browser.profiles import ProfileStore
        from browser.session_manager import SessionManager, load_config

        try:
            sm_config = load_config(config.sessions_config or "sessions.toml")
        except ValueError as exc:
            print(f"fleet service: {exc}", file=sys.stderr)
            return 2
        profiles = ProfileStore(None)
        session_manager = SessionManager(profiles, sm_config, say=lambda line: None)

    service = WorkflowService(config, session_manager=session_manager,
                              say=lambda line: print(line, flush=True))
    # the shipped runner: `acceptance` schedules run the local account flow
    service.workflows["acceptance"] = acceptance_runner(service, config.profiles)

    def _stop(signum, frame):
        service.stop()

    for sig in ("SIGINT", "SIGTERM"):
        handler = getattr(signal, sig, None)
        if handler is not None:
            try:
                signal.signal(handler, _stop)
            except (ValueError, OSError):
                pass

    async def run():
        if args.once:
            await service.supervisor.pass_once()
            return
        await service.run_until_stopped()

    try:
        asyncio.run(run())
    except (KeyboardInterrupt, InterruptedError):
        pass
    finally:
        service.close()
    if not args.once:
        print("[service] stopped; the database is consistent and runs resume on "
              "the next start.")
    return 0


import argparse  # noqa: E402

from browser.profiles import ProfileStore  # noqa: E402
from logger import setup_console_logging  # noqa: E402


if __name__ == "__main__":
    import sys

    sys.exit(main(sys.argv[1:]))
