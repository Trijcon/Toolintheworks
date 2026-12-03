"""Command-line entry point for the fleet.

Usage:
    python -m fleet status [DB_PATH]     show job counts for a fleet database
    python -m fleet enqueue KIND [DB_PATH] --payload '{"json": ...}'
                                         add one job (for wiring tests)
"""

import argparse
import json
import sys

from .jobs import JobSpec
from .store import JobStore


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


def _enqueue(store: JobStore, kind: str, payload: str, max_attempts: int, timeout_s: float) -> int:
    try:
        payload_dict = json.loads(payload) if payload else {}
    except json.JSONDecodeError as exc:
        print(f"Payload is not valid JSON: {exc}", file=sys.stderr)
        return 1
    job_id = store.enqueue(
        JobSpec(kind=kind, payload=payload_dict, max_attempts=max_attempts, timeout_s=timeout_s)
    )
    print(f"Enqueued job {job_id} (kind={kind})")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="fleet", description="Fleet job tools.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    status_parser = subparsers.add_parser("status", help="Show job counts.")
    status_parser.add_argument("db", nargs="?", default="fleet.db", help="Path to the fleet database.")

    enqueue_parser = subparsers.add_parser("enqueue", help="Add one job.")
    enqueue_parser.add_argument("kind", help="Job kind (must match a registered handler).")
    enqueue_parser.add_argument("db", nargs="?", default="fleet.db", help="Path to the fleet database.")
    enqueue_parser.add_argument("--payload", default="{}", help="JSON payload for the job.")
    enqueue_parser.add_argument("--max-attempts", type=int, default=3)
    enqueue_parser.add_argument("--timeout-s", type=float, default=60.0)

    args = parser.parse_args(argv)
    try:
        store = JobStore(args.db)
    except Exception as exc:
        print(f"Could not open {args.db}: {exc}", file=sys.stderr)
        return 1
    try:
        if args.command == "status":
            return _status(store)
        if args.command == "enqueue":
            return _enqueue(store, args.kind, args.payload, args.max_attempts, args.timeout_s)
        return 1
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
