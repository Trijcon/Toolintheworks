"""`python -m fleet sessions`: persistent browser profiles from the command line.

    python -m fleet sessions create tester
    python -m fleet sessions open tester --url http://127.0.0.1:8000/
    python -m fleet sessions open tester --url http://127.0.0.1:8000/ --age 30d
    python -m fleet sessions snapshot tester --out states/tester.json
    python -m fleet sessions restore copy --state states/tester.json --age 30d
    python -m fleet sessions list / show tester / delete tester
    python -m fleet sessions demo        # the whole lifecycle on a local test site

Profiles live under ``profiles/`` (``--root`` elsewhere, or the
TOOLINTHEWORKS_PROFILES variable). The directory holds real sessions -
cookies are credentials - and is gitignored.

Browsers open headless (``--headed`` shows the window), so this works on
a server without a display. ``--age`` / ``--now`` simulate time for the
scripts inside a page and are limited to test environments: local
addresses, or ``--authorized`` for an environment whose owners permit
it. Nothing is ever added to a profile between opens.
"""

import argparse
import asyncio
import json
import re
import sys
import tempfile
import time
from datetime import datetime, timedelta

from browser.clock import PageClock, format_duration, parse_duration, parse_moment
from browser.exceptions import BrowserError
from browser.profiles import (
    ProfileStore,
    default_root,
    format_pairs,
    open_profile,
    restore,
    snapshot,
    visit,
)
from fleet.proxies import ProxyPool, as_playwright
from logger import redact_url, setup_console_logging


def add_sessions_parser(subparsers) -> None:
    """Add the ``sessions`` command and its actions to the fleet parser.

    Every action takes the same options, so they can be written after it:
    ``sessions open tester --url ... --age 30d --root /tmp/p``.
    """
    parser = subparsers.add_parser(
        "sessions", help="Persistent browser profiles: the session lifecycle."
    )
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--root", default=None,
        help="Profile directory (default: profiles/, or TOOLINTHEWORKS_PROFILES).",
    )
    common.add_argument("--headed", action="store_true", help="Show the browser window.")
    actions = parser.add_subparsers(dest="action", required=True)

    create = actions.add_parser("create", parents=[common], help="Create a profile.")
    create.add_argument("name")
    create.add_argument(
        "--renew-after", default="7d",
        help="Age at which the session is reported due for renewal (e.g. 7d; 'never').",
    )
    create.add_argument("--user-agent", default=None, help="User agent for every open.")
    create.add_argument("--locale", default=None, help="Locale, e.g. en-US.")
    create.add_argument("--timezone", default=None, help="Time zone, e.g. America/New_York.")
    create.add_argument("--viewport", default=None, help="Window size like 1280x720.")
    create.add_argument(
        "--proxy", default=None,
        help="Proxy URL (scheme://user:pass@host:port). It is stored with the profile: "
             "keep the profile directory private.",
    )

    actions.add_parser("list", parents=[common], help="List profiles.")

    show = actions.add_parser("show", parents=[common], help="One profile and its history.")
    show.add_argument("name")

    open_p = actions.add_parser(
        "open", parents=[common], help="Launch the profile, visit URL(s), close it again."
    )
    open_p.add_argument("name")
    open_p.add_argument(
        "--url", dest="urls", action="append", required=True, help="URL to load (repeatable)."
    )
    open_p.add_argument(
        "--age", default=None,
        help="Simulated time since the session began (e.g. 30d), for scripts in the page.",
    )
    open_p.add_argument(
        "--now", default=None,
        help="Simulated start of the page's clock, ISO 8601 (e.g. 2026-06-01T12:00:00).",
    )
    open_p.add_argument(
        "--authorized", action="store_true",
        help="The environment permits time-simulation tests: required to combine "
             "--age/--now with a URL that is not a local address.",
    )
    open_p.add_argument("--screenshot", default=None, help="Save a picture of the last page.")

    snapshot_p = actions.add_parser(
        "snapshot", parents=[common],
        help="Save the profile's cookies and local storage to a file.",
    )
    snapshot_p.add_argument("name")
    snapshot_p.add_argument("--out", required=True, help="State file to write.")

    restore_p = actions.add_parser(
        "restore", parents=[common], help="Empty the profile and load a state file into it."
    )
    restore_p.add_argument("name")
    restore_p.add_argument("--state", required=True, help="State file written by snapshot.")
    restore_p.add_argument(
        "--age", default="0s",
        help="How much of the cookies' lifetime has passed since the state was "
             "captured (e.g. 30d): expiries move closer, lapsed cookies are left out.",
    )

    delete = actions.add_parser(
        "delete", parents=[common], help="Delete a profile and its directory."
    )
    delete.add_argument("name")
    delete.add_argument("--yes", action="store_true", help="Do not ask for confirmation.")

    demo = actions.add_parser(
        "demo", parents=[common],
        help="Run the whole lifecycle on a local test site (nothing leaves this "
             "machine; uses a temporary profile directory).",
    )
    demo.add_argument(
        "--keep", action="store_true",
        help="Keep the demo profiles under --root (they must not exist yet).",
    )


def _reason(exc: Exception) -> str:
    """The error and, on the same line, what the browser reported underneath
    (``Navigation failed`` alone does not say why)."""
    cause = exc.__cause__
    first_line = str(cause).strip().splitlines()[0][:200] if cause is not None else ""
    return f"{exc} ({first_line})" if first_line else str(exc)


def handle_sessions(args) -> int:
    if args.action == "demo":
        return _demo(args)
    setup_console_logging()
    with ProfileStore(args.root) as store:
        return _run(_HANDLERS[args.action], store, args)


def _run(handler, store, args) -> int:
    try:
        return handler(store, args)
    except (BrowserError, ValueError) as exc:
        print(f"sessions {args.action}: {_reason(exc)}", file=sys.stderr)
        return 1


# --- profiles --------------------------------------------------------------------


def _viewport(text: str) -> dict:
    match = re.fullmatch(r"(\d+)\s*[xX]\s*(\d+)", text.strip())
    if match is None:
        raise ValueError(f"{text!r} is not a viewport; write it like 1280x720.")
    return {"width": int(match.group(1)), "height": int(match.group(2))}


def _renew_after(text: str) -> float:
    return 0.0 if text.strip().lower() == "never" else parse_duration(text).total_seconds()


def _create(store, args) -> int:
    options = {}
    if args.user_agent:
        options["user_agent"] = args.user_agent
    if args.locale:
        options["locale"] = args.locale
    if args.timezone:
        options["timezone_id"] = args.timezone
    if args.viewport:
        options["viewport"] = _viewport(args.viewport)
    if args.proxy:
        # a pool of one: its parser and Playwright conversion are the project's
        options["proxy"] = as_playwright(ProxyPool([args.proxy]).acquire())
    profile = store.create(args.name, renew_after_s=_renew_after(args.renew_after),
                           launch_options=options)
    print(f"[sessions] created {profile.name}: {profile.path}")
    return 0


def _list(store, args) -> int:
    profiles = store.list()
    if not profiles:
        print("no profiles (python -m fleet sessions create NAME)")
        return 0
    print(f"Profiles in {store.root}:")
    for profile in profiles:
        last = _ago(profile.last_opened_at) if profile.last_opened_at else "never"
        print(f"  {profile.name:<16} age {format_duration(profile.age()):<10} "
              f"opens {profile.opens:<4} visits {profile.visits:<4} last opened {last}")
    return 0


def _show(store, args) -> int:
    profile = store.get(args.name)
    print(profile.name)
    print(f"  session began   {_when(profile.created_at)} ({format_duration(profile.age())} ago)")
    print(f"  opened          {profile.opens} time(s), {profile.visits} visit(s), "
          f"last {_ago(profile.last_opened_at) if profile.last_opened_at else 'never'}")
    print(f"  policy          {_policy_line(profile)}")
    if profile.origins:
        print(f"  origins         {', '.join(profile.origins)}")
    if profile.launch_options:
        print(f"  launch options  {_options_text(profile.launch_options)}")
    print(f"  directory       {profile.path}")
    print("  history")
    for event in store.events(profile.name):
        detail = f" ({event['detail']})" if event["detail"] else ""
        print(f"    {_when(event['at'])}  {event['kind']}{detail}")
    return 0


def _delete(store, args) -> int:
    profile = store.get(args.name)
    if not args.yes and not _confirm(f"Delete profile {profile.name} and everything in "
                                     f"{profile.path}? [y/N] "):
        print("cancelled")
        return 0
    store.delete(profile.name)
    print(f"[sessions] deleted {profile.name} ({profile.path})")
    return 0


def _confirm(question: str) -> bool:
    try:
        answer = input(question)
    except EOFError:
        answer = ""               # nobody is at the keyboard: that is a no
    return answer.strip().lower().startswith("y")


def _options_text(options: dict) -> str:
    shown = {}
    for key, value in options.items():
        proxy = value.get("server") if key == "proxy" and isinstance(value, dict) else None
        shown[key] = redact_url(proxy) if proxy is not None else value
    return json.dumps(shown)


def _policy_line(profile, now: float | None = None) -> str:
    age = format_duration(profile.age(now))
    if profile.renew_after_s <= 0:
        return f"renewal never due (age {age})"
    limit = format_duration(timedelta(seconds=profile.renew_after_s))
    state = "due for renewal" if profile.due_for_renewal(now) else "ok"
    return f"{state} (age {age}, renew after {limit})"


# --- the lifecycle ---------------------------------------------------------------


def _open(store, args) -> int:
    age = parse_duration(args.age) if args.age else None
    now = parse_moment(args.now) if args.now else None
    return asyncio.run(_open_async(store, args, age, now))


async def _open_async(store, args, age, now) -> int:
    profile = store.get(args.name)
    clock = PageClock.for_visit(
        args.urls, created_at=profile.created_at, age=age, now=now, authorized=args.authorized
    )
    tag = f"[sessions] {profile.name}"
    print(f"{tag}: opening (age {format_duration(profile.age())}, open #{profile.opens + 1}, "
          f"{'headed' if args.headed else 'headless'})")
    if clock is not None:
        what = f"simulated age {format_duration(age)}" if age is not None else "simulated start"
        print(f"{tag}: {what}: the page's clock runs from "
              f"{clock.start.isoformat(timespec='seconds')}")
    results = []
    try:
        async with open_profile(store, profile.name, headless=not args.headed,
                                clock=clock) as (_, session):
            for url in args.urls:
                result = await visit(session, url)
                results.append(result)
                _print_visit(tag, result)
            if args.screenshot:
                await session.pages[0].screenshot(path=args.screenshot)
                print(f"{tag}: screenshot saved: {args.screenshot}")
    finally:
        if results:
            store.record_visits(store.get(args.name), len(results),
                                origins=[result["origin"] for result in results])
    profile = store.get(args.name)
    # the policy is read at the simulated moment, like everything else the run sees
    print(f"{tag}: {_policy_line(profile, clock.start.timestamp() if age is not None else None)}")
    print(f"{tag}: closed; state kept in {profile.path}")
    return 0


def _print_visit(tag: str, result: dict) -> None:
    print(f"{tag}: {result['url']} - {json.dumps(result['title'])}")
    report = result["report"]
    if isinstance(report, dict):
        print(f"{tag}:   page says: {format_pairs(report)}")
    elif report is not None:
        print(f"{tag}:   page says: {json.dumps(report)}")
    for error in result["errors"]:
        print(f"{tag}:   page error: {error}")


def _snapshot(store, args) -> int:
    result = asyncio.run(snapshot(store, args.name, args.out, headless=not args.headed))
    print(f"[sessions] {args.name}: snapshot -> {result['path']} "
          f"({result['cookies']} cookie(s), {result['origins']} origin(s))")
    print("[sessions] the file holds session cookies - treat it like a password")
    return 0


def _restore(store, args) -> int:
    age = parse_duration(args.age)
    result = asyncio.run(restore(store, args.name, args.state, age=age,
                                 headless=not args.headed))
    lapsed = f", {result['expired']} past their time" if result["expired"] else ""
    print(f"[sessions] {args.name}: restored from {args.state} - "
          f"{result['cookies']} cookie(s){lapsed}, {result['origins']} origin(s)")
    if age:
        print(f"[sessions] cookies are {format_duration(age)} into their lifetime "
              "(the browser's clock, not the page's, decides when a cookie lapses)")
    return 0


def _demo(args) -> int:
    from browser.testsite import lifecycle_demo

    def run(root) -> int:
        setup_console_logging()
        with ProfileStore(root) as store:
            try:
                asyncio.run(lifecycle_demo(store, headless=args.headed))
            except (BrowserError, ValueError) as exc:
                print(f"sessions demo: {_reason(exc)}", file=sys.stderr)
                return 1
        return 0

    if args.keep:
        print(f"Demo profiles are kept under {args.root or default_root()}")
        return run(args.root)
    # a fresh directory every time: the demo leaves nothing behind
    with tempfile.TemporaryDirectory(prefix="toolintheworks-demo-") as tmp:
        return run(tmp)


def _ago(when: float | None) -> str:
    seconds = int(time.time() - when)
    if seconds < 60:
        return f"{seconds}s ago"
    return f"{format_duration(timedelta(seconds=seconds))} ago"


def _when(when: float) -> str:
    return datetime.fromtimestamp(when).strftime("%Y-%m-%d %H:%M:%S")


# action -> handler(store, args); resolved when a command runs
_HANDLERS = {
    "create": _create,
    "list": _list,
    "show": _show,
    "open": _open,
    "snapshot": _snapshot,
    "restore": _restore,
    "delete": _delete,
}
