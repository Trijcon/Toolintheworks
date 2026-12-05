"""Command-line entry point for the fleet.

Usage:
    python -m fleet status [DB_PATH]     show job counts for a fleet database
    python -m fleet enqueue KIND [DB_PATH] --payload '{"json": ...}'
                                         add one job (for wiring tests)
    python -m fleet worker --backend redis://vps:6379/0 --handlers roblox.jobs:HANDLERS
                                         run a distributed worker (long-running)
    python -m fleet worker --db fleet.db --handlers roblox.jobs:HANDLERS
                                         local worker against SQLite
    python -m fleet service --config service.toml   # the workflow service
    python -m fleet sessions create tester
    python -m fleet sessions open tester --url http://127.0.0.1:8000/
                                         persistent browser profiles
"""

import argparse
import asyncio
import json
import logging
import os
import sys

from logger import redact_url, setup_console_logging

from .jobs import JobSpec
from .sessions import add_sessions_parser, handle_sessions
from .store import JobStore
from .worker_runner import run_worker_forever

# `python -m fleet` runs this file as "__main__": getLogger(__name__) would
# sit outside the packages setup_console_logging() shows at INFO, and the
# "Connected to queue" line was silently dropped.
logger = logging.getLogger("fleet.__main__")


def _status(store: JobStore) -> int:
    counts = store.counts()
    total = sum(counts.values())
    width = max((len(name) for name in counts), default=5)
    print(f"Job store: {total} job(s)")
    for name, count in counts.items():
        bar = "#" * min(count, 40)
        print(f"  {name:<{width}}  {count:>5}  {bar}")
    unfinished = store.unfinished_count()
    if unfinished:
        print(f"  {unfinished} job(s) still unfinished")
    return 0


def _enqueue(store: JobStore, kind: str, payload: str, max_attempts: int, timeout_s: float,
             runs_on: str = "") -> int:
    try:
        payload_dict = json.loads(payload) if payload else {}
    except json.JSONDecodeError as exc:
        print(f"Payload is not valid JSON: {exc}", file=sys.stderr)
        return 1
    job_id = store.enqueue(
        JobSpec(kind=kind, payload=payload_dict, max_attempts=max_attempts,
                timeout_s=timeout_s, runs_on=runs_on)
    )
    print(f"Enqueued job {job_id} (kind={kind})")
    return 0


def _worker(args) -> int:
    # without this the pool's INFO logs (startup banner, job results) are
    # dropped and an idle worker is indistinguishable from a hung one
    setup_console_logging()
    handlers_spec = args.handlers
    if args.backend:
        from .redis_store import RedisJobStore

        try:
            store = RedisJobStore.from_url(args.backend)
        except Exception as exc:
            print(f"Could not connect to Redis: {exc}", file=sys.stderr)
            return 1
        logger.info("Connected to queue %s", redact_url(args.backend))
    else:
        store = JobStore(args.db)
    try:
        asyncio.run(
            run_worker_forever(
                store,
                handlers_spec,
                concurrency=args.concurrency,
                lease_s=args.lease,
                heartbeat_interval_s=args.heartbeat,
                reap_interval_s=args.reap,
                env=args.env,
            )
        )
    except KeyboardInterrupt:
        print("\nWorker stopped. Jobs you were running will be requeued "
              "automatically when their leases expire.")
    except ModuleNotFoundError as exc:
        print(f"Could not load handlers ({handlers_spec}): {exc}", file=sys.stderr)
        return 1
    finally:
        store.close()
    return 0


def _open_store(args):
    """Open the job store: Redis when --backend is given, else SQLite."""
    if getattr(args, "backend", None):
        from .redis_store import RedisJobStore

        return RedisJobStore.from_url(args.backend)
    return JobStore(args.db)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="fleet", description="Fleet job tools.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    status_parser = subparsers.add_parser("status", help="Show job counts.")
    status_parser.add_argument("db", nargs="?", default="fleet.db", help="Path to the fleet database.")
    status_parser.add_argument(
        "--backend", default=None, help="Redis URL for distributed fleets (overrides db)."
    )

    enqueue_parser = subparsers.add_parser("enqueue", help="Add one job.")
    enqueue_parser.add_argument("kind", help="Job kind (must match a registered handler).")
    enqueue_parser.add_argument("db", nargs="?", default="fleet.db", help="Path to the fleet database.")
    enqueue_parser.add_argument(
        "--backend", default=None, help="Redis URL for distributed fleets (overrides db)."
    )
    enqueue_parser.add_argument("--payload", default="{}", help="JSON payload for the job.")
    enqueue_parser.add_argument("--max-attempts", type=int, default=3)
    enqueue_parser.add_argument("--timeout-s", type=float, default=60.0)
    enqueue_parser.add_argument(
        "--runs-on", default="",
        help="Environment tag: only workers with --env matching this will run the job.",
    )

    worker_parser = subparsers.add_parser(
        "worker", help="Run a worker process against a shared job store."
    )
    worker_parser.add_argument(
        "--backend", default=None, help="Redis URL for distributed fleets (e.g. redis://vps:6379/0)."
    )
    worker_parser.add_argument(
        "--db", default="fleet.db", help="SQLite path when --backend is omitted."
    )
    worker_parser.add_argument(
        "--handlers", default="roblox.jobs:HANDLERS",
        help="module:TOOLS or module:HANDLERS spec resolving to a ToolRegistry/dict.",
    )
    worker_parser.add_argument("--concurrency", type=int, default=4)
    worker_parser.add_argument("--lease", type=float, default=60.0)
    worker_parser.add_argument("--heartbeat", type=float, default=20.0)
    worker_parser.add_argument("--reap", type=float, default=30.0)
    worker_parser.add_argument(
        "--env", default=os.environ.get("FLEET_ENV", ""),
        help="This worker's environment tag (claims jobs whose runs_on is empty or matching).",
    )

    add_sessions_parser(subparsers)

    endurance_parser = subparsers.add_parser(
        "endurance",
        help="Run the workflow service on a schedule and measure it "
             "(the 24-hour evidence).")
    endurance_parser.add_argument("--hours", type=float, default=24.0)
    endurance_parser.add_argument("--every-s", type=float, default=300.0)
    endurance_parser.add_argument("--minutes", type=float, default=None)
    endurance_parser.add_argument("--work", default="endurance")

    service_parser = subparsers.add_parser(
        "service", help="The workflow service: schedules + the recovery supervisor.")
    service_parser.add_argument("--config", default="service.toml")
    service_parser.add_argument("--init", action="store_true",
                                help="Write the starter configuration and exit.")
    service_parser.add_argument("--once", action="store_true",
                                help="One supervisor pass, then exit.")

    args = parser.parse_args(argv)

    if args.command == "worker":
        return _worker(args)
    if args.command == "sessions":
        return handle_sessions(args)
    if args.command == "service":
        from .service import main as service_main

        return service_main(["--config", args.config,
                             *(["--init"] if args.init else []),
                             *(["--once"] if args.once else [])])
    if args.command == "endurance":
        from .endurance import main as endurance_main

        argv = ["--hours", str(args.hours), "--every-s", str(args.every_s),
                "--work", args.work]
        if args.minutes is not None:
            argv += ["--minutes", str(args.minutes)]
        return endurance_main(argv)

    try:
        store = _open_store(args)
    except Exception as exc:
        print(f"Could not open job store: {exc}", file=sys.stderr)
        return 1
    try:
        if args.command == "status":
            return _status(store)
        if args.command == "enqueue":
            return _enqueue(store, args.kind, args.payload, args.max_attempts,
                            args.timeout_s, args.runs_on)
        return 1
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
