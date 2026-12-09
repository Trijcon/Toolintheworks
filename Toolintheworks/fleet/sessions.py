"""`python -m fleet sessions`: persistent browser profiles and the session manager.

    python -m fleet sessions create tester
    python -m fleet sessions open tester --url http://127.0.0.1:8000/
    python -m fleet sessions open tester --url http://127.0.0.1:8000/ --age 30d
    python -m fleet sessions snapshot tester --out states/tester.json
    python -m fleet sessions restore copy --state states/tester.json --age 30d
    python -m fleet sessions list / show tester / metrics / delete tester
    python -m fleet sessions demo           # the whole lifecycle on a local test site
    python -m fleet sessions experiment     # four clocks at 1, 7, 30, 90 and 365 days
    python -m fleet sessions manage --init                    # writes sessions.toml
    python -m fleet sessions manage --config sessions.toml    # keeps profiles healthy

Profiles live under ``profiles/`` (``--root`` elsewhere, or the
TOOLINTHEWORKS_PROFILES variable). The directory holds real sessions -
cookies are credentials - and is gitignored.

Browsers open headless (``--headed`` shows the window), so this works on
a server without a display. ``--age`` / ``--now`` simulate time for the
scripts inside a page. They need a test profile (``create --test``) and
a local address, or ``--authorized`` for an environment whose owners
permit it. Nothing is ever added to a profile between its real opens.
"""

import argparse
import asyncio
import json
import re
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

from browser.clock import PageClock, format_duration, parse_duration, parse_moment
from browser.environments import BUILTIN_PRESETS
from browser.exceptions import BrowserError
from browser.profiles import (
    LIVE,
    TEST,
    ProfileStore,
    default_root,
    format_pairs,
    format_policy,
    open_profile,
    proxy_option,
    restore,
    snapshot,
    visit,
)
from logger import redact_url, setup_console_logging

DEFAULT_CONFIG = "sessions.toml"
DEFAULT_AGES = "1,7,30,90,365"


def add_sessions_parser(subparsers) -> None:
    """Add the ``sessions`` command and its actions to the fleet parser.

    Every action takes the same options, so they can be written after it:
    ``sessions open tester --url ... --age 30d --root /tmp/p``.
    """
    parser = subparsers.add_parser(
        "sessions", help="Persistent browser profiles and the session manager."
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
    create.add_argument(
        "--test", action="store_true",
        help="A test profile: the only kind that may have a simulated page clock, "
             "and the kind live workflows refuse.",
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
        help="Simulated time since the session began (e.g. 30d), for scripts in the page. "
             "Needs a test profile.",
    )
    open_p.add_argument(
        "--now", default=None,
        help="Simulated start of the page's clock, ISO 8601 (e.g. 2026-06-01T12:00:00). "
             "Needs a test profile.",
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
    snapshot_p.add_argument(
        "--out", default=None,
        help="State file to write (default: the store's own snapshots/<name>/ directory).",
    )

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

    metrics_p = actions.add_parser(
        "metrics", parents=[common],
        help="What has happened to every profile: maintenance runs, durations, recoveries.",
    )
    metrics_p.add_argument("--json", action="store_true", help="Print the numbers as JSON.")

    demo = actions.add_parser(
        "demo", parents=[common],
        help="Run the whole lifecycle on a local test site (nothing leaves this "
             "machine; uses a temporary profile directory).",
    )
    demo.add_argument(
        "--keep", action="store_true",
        help="Keep the demo profiles under --root (they must not exist yet).",
    )

    experiment = actions.add_parser(
        "experiment", parents=[common],
        help="Measure one session at several ages: page clock, real time, cookies and "
             "the server's view (isolated: bundled local site, test profiles, a "
             "temporary profile directory).",
    )
    experiment.add_argument(
        "--ages", default=DEFAULT_AGES, help=f"Ages in days, comma-separated (default {DEFAULT_AGES})."
    )
    experiment.add_argument("--out", default=None, help="Also write the results to this JSON file.")
    experiment.add_argument("--json", action="store_true", help="Print the results as JSON only.")

    age = actions.add_parser(
        "age", parents=[common],
        help="Apply synthetic client-side age to a TEST profile: the tool record, "
             "stored cookie expiries and client-side state all move to the chosen "
             "age; server-side history is untouched.",
    )
    age.add_argument("name", help="A TEST profile (create with: sessions create NAME --test).")
    age.add_argument("--days", type=float, default=30.0,
                     help="The synthetic age in days (default 30).")
    age.add_argument(
        "--only", default="cookies,storage,record",
        help="Comma-separated dimensions to age (cookies, storage, record; "
             "default all).")

    env = actions.add_parser(
        "env", parents=[common],
        help="Show or set a profile's browser environment configuration "
             "(client identity, viewport, locale, timezone, rendering "
             "seeds, navigator overrides).",
    )
    env.add_argument("name", help="The profile to configure.")
    env.add_argument("--set", action="append", default=[],
                     help="KEY=VALUE (repeatable). Known keys: user_agent, "
                          "locale, timezone_id, viewport, screen, color_scheme, "
                          "reduced_motion, device_scale_factor, is_mobile, "
                          "has_touch, extra_headers, geolocation, permissions, "
                          "offline, args, firefox_user_prefs, _navigator, "
                          "_rendering. Values parse as JSON when possible.")
    env.add_argument("--preset", default=None,
                     help="Apply a built-in coherent preset "
                          f"(known: {', '.join(BUILTIN_PRESETS)}).")
    env.add_argument("--remove", action="store_true",
                     help="Remove the stored environment configuration.")

    manage = actions.add_parser(
        "manage", parents=[common],
        help="Run the session manager: create, maintain, restore and retire the profiles "
             "a configuration lists, on their schedule, until stopped.",
    )
    manage.add_argument("--config", default=DEFAULT_CONFIG,
                        help=f"Configuration file (default: {DEFAULT_CONFIG}).")
    manage.add_argument("--init", action="store_true",
                        help=f"Write the commented starter configuration to --config and stop.")
    manage.add_argument("--once", action="store_true",
                        help="Run one round now and stop (for an outside scheduler).")


def handle_sessions(args) -> int:
    if args.action == "demo":
        return _demo(args)
    if args.action == "experiment":
        return _attempt(args.action, lambda: _experiment(args))
    if args.action == "age":
        return _attempt(args.action, lambda: _age(args))
    if args.action == "env":
        return _attempt(args.action, lambda: _env(args))
    if args.action == "manage":
        return _attempt(args.action, lambda: _manage(args))
    setup_console_logging()
    with ProfileStore(args.root) as store:
        return _run(_HANDLERS[args.action], store, args)


def _run(handler, store, args) -> int:
    try:
        return handler(store, args)
    except (BrowserError, ValueError) as exc:
        print(f"sessions {args.action}: {_reason(exc)}", file=sys.stderr)
        return 1


def _attempt(action: str, work) -> int:
    try:
        return work()
    except (BrowserError, ValueError) as exc:
        print(f"sessions {action}: {_reason(exc)}", file=sys.stderr)
        return 1


def _reason(exc: Exception) -> str:
    """The error and, on the same line, what the browser reported underneath
    (``Navigation failed`` alone does not say why)."""
    cause = exc.__cause__
    first_line = str(cause).strip().splitlines()[0][:200] if cause is not None else ""
    return f"{exc} ({first_line})" if first_line else str(exc)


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
        options["proxy"] = proxy_option(args.proxy)
    profile = store.create(args.name, renew_after_s=_renew_after(args.renew_after),
                           launch_options=options, kind=TEST if args.test else LIVE)
    print(f"[sessions] created {profile.name} ({profile.kind}): {profile.path}")
    return 0


def _list(store, args) -> int:
    profiles = store.list()
    if not profiles:
        print("no profiles (python -m fleet sessions create NAME)")
        return 0
    print(f"Profiles in {store.root}:")
    for profile in profiles:
        last = _ago(profile.last_opened_at) if profile.last_opened_at else "never"
        print(f"  {profile.name:<16} {profile.kind:<5} {profile.status:<10} g{profile.generation}  "
              f"age {format_duration(profile.age()):<10} opens {profile.opens:<4} "
              f"visits {profile.visits:<4} last opened {last}")
    return 0


def _show(store, args) -> int:
    profile = store.get(args.name)
    print(profile.name)
    print(f"  kind            {profile.kind}")
    print(f"  status          {profile.status}, generation {profile.generation}")
    print(f"  session began   {_when(profile.created_at)} ({format_duration(profile.age())} ago)")
    print(f"  opened          {profile.opens} time(s), {profile.visits} visit(s), "
          f"last {_ago(profile.last_opened_at) if profile.last_opened_at else 'never'}")
    print(f"  policy          {format_policy(profile.policy)}")
    if profile.last_maintenance_at:
        print(f"  maintenance     {profile.maintenances} ok, {profile.failures} unhealthy "
              f"(this generation), last {_ago(profile.last_maintenance_at)}")
    if profile.restores:
        print(f"  restores        {profile.restores} (this generation)")
    print(f"  renewal         {_policy_line(profile)}")
    if profile.origins:
        print(f"  origins         {', '.join(profile.origins)}")
    if profile.launch_options:
        print(f"  launch options  {_options_text(profile.launch_options)}")
    saved = store.snapshots(profile.name)
    if saved:
        print("  snapshots       " + "; ".join(
            f"{snap['kind']} {Path(snap['path']).name} ({_ago(snap['captured_at'])})"
            for snap in saved))
    print(f"  directory       {profile.path}")
    print("  history")
    for event in store.events(profile.name):
        detail = f" ({event['detail']})" if event["detail"] else ""
        print(f"    {_when(event['at'])}  {event['kind']}{detail}")
    return 0


def _metrics(store, args) -> int:
    data = store.metrics()
    if args.json:
        print(json.dumps(data, indent=2))
        return 0
    if not data["profiles"]:
        print("no profiles")
        return 0
    header = (f"  {'profile':<16} {'status':<12} {'age':<10} {'runs':>5} {'ok':>4} {'unhlth':>7} "
              f"{'skipped':>8} {'restored':>9} {'rebuilt':>8} {'retired':>8} {'snaps':>6} "
              f"{'mean ms':>9} {'since last':<11}")
    print(f"Metrics for {store.root}:")
    print(header)
    for name, item in data["profiles"].items():
        state = f"{item['status']}/g{item['generation']}"
        since = (_ago(time.time() - item["since_last_maintenance_s"])
                 if item["since_last_maintenance_s"] is not None else "never")
        mean = item["duration_ms"]["mean"]
        print(f"  {name:<16} {state:<12} {_age_text(item['age_s']):<10} {item['runs']:>5} "
              f"{item['ok']:>4} {item['unhealthy']:>7} {item['skipped']:>8} "
              f"{item['restored']:>9} {item['rebuilt']:>8} {item['retired']:>8} "
              f"{item['snapshots']:>6} {mean if mean is not None else '-':>9} {since:<11}")
    totals = data["totals"]
    print(f"  {'total':<16} {totals['profiles']} profile(s){'':<2} {'':<10} {totals['runs']:>5} "
          f"{totals['ok']:>4} {totals['unhealthy']:>7} {totals['skipped']:>8} "
          f"{totals['restored']:>9} {totals['rebuilt']:>8} {totals['retired']:>8} "
          f"{totals['snapshots']:>6}")
    return 0


def _age_text(seconds) -> str:
    return format_duration(timedelta(seconds=seconds)) if seconds is not None else "-"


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
    if result["cookies"]:
        print(f"{tag}:   cookies: " + ", ".join(
            f"{cookie['name']} ({_left(cookie['expires_in_s'])})" for cookie in result["cookies"]))
    for error in result["errors"]:
        print(f"{tag}:   page error: {error}")


def _left(seconds) -> str:
    return f"{format_duration(timedelta(seconds=seconds))} left" if seconds is not None else "session cookie"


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


# --- the demo and the experiment --------------------------------------------------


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


def _age(args) -> int:
    from browser.aging import AgingPlan, apply_session_age

    try:
        aging_plan = AgingPlan(
            days=args.days,
            dimensions=tuple(d.strip() for d in args.only.split(",") if d.strip()),
        )
    except ValueError as exc:
        print(f"sessions age: {exc}", file=sys.stderr)
        return 2

    def run(root) -> int:
        with ProfileStore(root) as store:
            report = asyncio.run(apply_session_age(
                store, args.name, aging_plan, headless=not args.headed))
        print(f"[sessions] {args.name}: {aging_plan.describe()}")
        print(f"   simulated client-side age: +{args.days:g}d")
        print(f"   cookies kept {report.get('cookies_kept', 'n/a')}, "
              f"expired {report.get('cookies_expired', 'n/a')}; "
              f"state timeline seeded on {report.get('origins_seeded', 0)} origin(s)")
        print(f"   actual elapsed during apply: {report['actual_elapsed_s']}s")
        print(f"   server-side history: untouched (reopens will show the server's own view)")
        return 0

    with tempfile.TemporaryDirectory(prefix="toolintheworks-age-") as tmp:
        return run(tmp)


def _env(args) -> int:
    import json as _json

    from browser.environments import BUILTIN_PRESETS, KNOWN_KEYS, normalize

    def run(root) -> int:
        with ProfileStore(root) as store:
            profile = store.get(args.name)
            current = dict(profile.launch_options or {})
            if args.remove:
                removed = {key: current.pop(key) for key in tuple(current)
                           if key in KNOWN_KEYS}
                store.set_policy(args.name, profile.policy, launch_options=current)
                print(f"[sessions] {args.name}: removed "
                      f"{len(removed)} environment setting(s)")
                return 0
            if args.preset:
                if args.preset not in BUILTIN_PRESETS:
                    print(f"sessions env: unknown preset {args.preset!r}. Known: "
                          f"{', '.join(sorted(BUILTIN_PRESETS))}", file=sys.stderr)
                    return 2
                current.update(BUILTIN_PRESETS[args.preset])
            for pair in args.set:
                key, _, raw = pair.partition("=")
                try:
                    value = _json.loads(raw)
                except _json.JSONDecodeError:
                    value = raw
                current[key.strip()] = value
            try:
                normalize({key: current[key] for key in current
                           if key in KNOWN_KEYS | {"_navigator", "_rendering"}})
            except ValueError as exc:
                print(f"sessions env: {exc}", file=sys.stderr)
                return 2
            store.set_policy(args.name, profile.policy, launch_options=current)
            shown = {key: current[key] for key in sorted(current)
                     if key in KNOWN_KEYS | {"_navigator", "_rendering"}}
            print(f"[sessions] {args.name} environment:")
            for key in sorted(shown):
                print(f"   {key} = {_json.dumps(shown[key])}")
            if args.preset:
                pass
            print("   applied on every open (client-side configuration; "
                  "server-side history untouched)")
        return 0

    return _attempt(args.action, run)


def _experiment(args) -> int:
    from browser.experiment import format_experiment, run_age_experiment

    ages = _ages(args.ages)

    def run(root) -> int:
        with ProfileStore(root) as store:
            results = asyncio.run(run_age_experiment(store, ages=ages, headless=args.headed))
        if args.json:
            print(json.dumps(results, indent=2))
        else:
            print(format_experiment(results))
        if args.out:
            Path(args.out).write_text(json.dumps(results, indent=2), encoding="utf-8")
            print(f"[sessions] results written to {args.out}", file=sys.stderr)
        return 0

    if args.root:
        return _attempt("experiment", lambda: run(args.root))
    # isolated by default: a temporary profile directory, the bundled local site
    with tempfile.TemporaryDirectory(prefix="toolintheworks-experiment-") as tmp:
        return _attempt("experiment", lambda: run(tmp))


def _ages(text: str) -> tuple:
    ages = []
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        if not part.isdigit():
            raise ValueError(f"Ages are whole numbers of days; got {part!r}.")
        ages.append(int(part))
    if not ages:
        raise ValueError("Give at least one age in days, e.g. --ages 1,7,30.")
    return tuple(ages)


# --- the session manager ----------------------------------------------------------


def _manage(args) -> int:
    from browser.session_manager import SessionManager, load_config, write_starter_config

    if args.init:
        try:
            written = write_starter_config(args.config)
        except ValueError as exc:
            print(f"sessions manage: {exc}", file=sys.stderr)
            return 1
        print(f"[sessions] wrote {written}. Edit it (the profiles to keep, their rules), "
              f"then run:\n  python -m fleet sessions manage --config {args.config}")
        return 0

    config = load_config(args.config)
    setup_console_logging()
    with ProfileStore(args.root or config.root) as store:
        manager = SessionManager(store, config, headless=args.headed, say=lambda line: print(line, flush=True))
        if args.once:
            asyncio.run(manager.run_once(trigger="once"))
            return 0
        try:
            asyncio.run(manager.run_forever())
        except KeyboardInterrupt:
            print("\n[sessions] manager stopped. Profiles are as their last finished "
                  "maintenance left them; start it again and it continues from there.")
    return 0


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
    "metrics": _metrics,
}
