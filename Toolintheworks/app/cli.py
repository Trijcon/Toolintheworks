"""Application CLI: accounts, registrations, settings, workflow engine.

Usage:
    python -m app accounts list
    python -m app accounts export --format json --out accounts.json
    python -m app registrations show [ID]
    python -m app config show / set KEY VALUE
    python -m app signup --dry-run                    # interactive signup
    python -m app workflow run signup                 # engine-driven workflow
    python -m app workflow run signup --profile NAME  # ... in a persistent browser profile
    python -m app workflow resume <RUN_ID>            # resume blocked/failed
    python -m app workflow status [RUN_ID]
    python -m app acceptance [--repeat 3]       # measured on the bundled local test site
"""

import argparse
import asyncio
import sys
from contextlib import asynccontextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from logger import setup_console_logging

from .database import connect
from .runs import WorkflowRunStore
from .states import COMPLETED, EMAIL_PENDING, EMAIL_VERIFIED, FAILED, FORM_FILLED
from .stores import AccountStore, RegistrationStore, SettingsStore
from .signup_flow import build_signup_workflow


def _stores(args):
    conn = connect(getattr(args, "db", "app.db"))
    return conn, AccountStore(conn), RegistrationStore(conn), SettingsStore(conn)


def _os_input_ready(tag: str) -> bool:
    """The form is typed through the OS: fail BEFORE the paid captcha solve
    when this machine cannot drive a display or the clipboard."""
    from .driver import check_os_input

    try:
        width, height = check_os_input()
    except RuntimeError as exc:
        print(f"[{tag}] preflight failed: {exc}", file=sys.stderr)
        return False
    print(f"[{tag}] OS input ready: display {width}x{height}, clipboard ok")
    return True


async def _confirm_session(session, tag: str) -> None:
    """Advisory: ask Roblox's API whether the new session is authenticated."""
    from roblox.auth import is_logged_in

    user = await is_logged_in(session)
    if user:
        print(f"[{tag}] verified: session is signed in as {user.username} "
              f"(id {user.user_id})")
    else:
        print(f"[{tag}] could not confirm the session through Roblox's API - "
              "check the account before relying on it")


async def _save_debug_shot(page, name: str) -> None:
    """Keep a picture of the last page: a headless run has no one watching."""
    try:
        path = f"signup_{name}.png"
        await page.screenshot(path=path)
        print(f"[{name}] screenshot saved: {path}")
    except Exception as exc:
        print(f"[{name}] screenshot failed: {exc}")


def _report_no_clearance(tag: str, exc: Exception) -> None:
    print(f"[{tag}] stopping before any signup attempt: {exc}\n"
          f"[{tag}] continuing without clearance would load the signup from "
          "this machine's own IP", file=sys.stderr)


async def _session_facts(page) -> str:
    """One line describing the browser exactly as the site's scripts see it
    (identity, automation flag, sizes): the first thing to compare when a
    run is challenged."""
    try:
        facts = await page.evaluate(
            "() => ({ua: navigator.userAgent, platform: navigator.platform,"
            " webdriver: navigator.webdriver,"
            " screen: `${screen.width}x${screen.height}`,"
            " view: `${innerWidth}x${innerHeight}`,"
            " window: `${outerWidth}x${outerHeight}`})")
        return (f"UA={facts['ua']!r} platform={facts['platform']!r} "
                f"webdriver={facts['webdriver']} screen={facts['screen']} "
                f"view={facts['view']} window={facts['window']}")
    except Exception as exc:
        return f"(not available: {type(exc).__name__})"


def cmd_accounts_list(args) -> int:
    conn, accounts, _, _ = _stores(args)
    accounts_list = accounts.list()
    if not accounts_list:
        print("no accounts recorded")
    for account in accounts_list:
        print(f"  {account['username']:<20} status={account['status']:<10} "
              f"email={account['email'] or '-'}")
    conn.close()
    return 0


def cmd_accounts_export(args) -> int:
    conn, accounts, _, _ = _stores(args)
    if args.format == "json":
        out = accounts.export_json(include_secrets=args.include_secrets)
    else:
        out = accounts.export_csv(include_secrets=args.include_secrets)
    if args.out:
        Path(args.out).write_text(out, encoding="utf-8")
        print(f"exported {len(accounts.list())} account(s) to {args.out}")
    else:
        print(out)
    conn.close()
    return 0


def cmd_registrations_show(args) -> int:
    conn, _, registrations, _ = _stores(args)
    if args.id:
        record = registrations.get(int(args.id))
        if record is None:
            print(f"registration {args.id} not found")
            return 1
        print(f"#{record['id']} {record['username']} state={record['state']}")
        if record["error"]:
            print(f"  error: {record['error']}")
        for entry in record["history"]:
            print(f"  {entry['state']:<16} {entry['note']}")
    else:
        active = registrations.list_active()
        if not active:
            print("no active registrations")
        for r in active:
            print(f"  #{r['id']} {r['username']:<20} state={r['state']}")
    conn.close()
    return 0


def cmd_config_show(args) -> int:
    conn, _, _, settings = _stores(args)
    for key, value in sorted(settings.all().items()):
        print(f"  {key} = {value}")
    conn.close()
    return 0


def cmd_config_set(args) -> int:
    conn, _, _, settings = _stores(args)
    settings.set(args.key, args.value)
    print(f"  {args.key} = {args.value}")
    conn.close()
    return 0


@asynccontextmanager
async def _workflow_browser(profile_name, profile_dir):
    """The run's browser. With a profile it is that profile's own browser,
    and the profile is claimed for the run: the session manager and the
    command line cannot use it meanwhile (and are told who holds it)."""
    from browser.manager import BrowserManager
    from browser.profiles import ProfileStore, claim_profile

    if not profile_dir:
        async with BrowserManager(headless=False, timeout_ms=30000) as manager:
            yield manager
        return
    with ProfileStore() as profiles:
        async with claim_profile(profiles, profile_name, purpose="workflow"):
            async with BrowserManager(headless=False, timeout_ms=30000,
                                      shared=False) as manager:
                yield manager


async def _signup(args):
    from .driver import OSFormDriver
    from .workflow import RegistrationWorkflow, generate_password
    from roblox.username import UsernameValidator, find_available
    from browser.manager import BrowserManager

    conn = connect(args.db)
    registrations = RegistrationStore(conn)
    accounts = AccountStore(conn)

    if not _os_input_ready("signup"):
        conn.close()
        return 1

    if args.resume:
        # RESUME: reuse the record's username/password; the workflow
        # skips steps that already happened (state-driven).
        record = registrations.get(int(args.resume))
        if record is None:
            print(f"registration {args.resume} not found")
            conn.close()
            return 1
        reg_id = record["id"]
        username = record["username"]
        print(f"resuming registration #{reg_id} ({record['state']}): {username}")
    else:
        check = await find_available(UsernameValidator(), max_attempts=15)
        username = check.username
        reg_id = registrations.create(username)
        print(f"registration #{reg_id}: username {username}")

    from .px import ClearanceUnavailableError, solve_signup_clearance

    if args.dry_run:
        # rehearsal only: no captcha spend, no proxy traffic, no account
        print("[signup] dry-run: form is filled and Sign Up is never clicked "
              "(captcha pre-solve skipped)")
        preflight = None
    else:
        try:
            preflight = await solve_signup_clearance()
        except ClearanceUnavailableError as exc:
            _report_no_clearance("signup", exc)
            registrations.set_error(reg_id, f"captcha pre-solve failed: {exc}")
            conn.close()
            return 1

    async with BrowserManager(headless=False, timeout_ms=30000) as manager:
        session_kwargs = {}
        if preflight:
            session_kwargs["proxy"] = preflight["proxy"]
            session_kwargs["user_agent"] = preflight["user_agent"]
        session = await manager.new_session(**session_kwargs)
        driver = OSFormDriver(session.pages[0] if session.pages
                              else await session.new_page())
        if preflight:
            await session.context.add_cookies(preflight["cookies"])
            print("[signup] PX clearance seeded before navigation")
        workflow = RegistrationWorkflow(
            registrations, accounts, driver,
            hold_timeout_s=args.hold_timeout,
            email_wait_s=args.email_wait,
        )
        state = await workflow.run(reg_id, dry_run=args.dry_run)
        print(f"final state: {state}")
        page = driver.page
        if state in (COMPLETED, EMAIL_PENDING, EMAIL_VERIFIED):
            if not args.dry_run:
                await _confirm_session(session, "signup")
        else:
            await _save_debug_shot(page, f"signup_{state}")
    record = registrations.get(reg_id)
    conn.close()
    return _signup_exit_code(record, dry_run=args.dry_run)


def _signup_exit_code(record: dict, dry_run: bool) -> int:
    """0 = account created (a dry run: form filled), 2 = parked at the
    press-and-hold, 1 = any other failure."""
    state = record["state"]
    if state in (COMPLETED, EMAIL_PENDING, EMAIL_VERIFIED):
        return 0
    if dry_run and state == FORM_FILLED:
        return 0
    if state == FAILED and record["error"].startswith("hold not completed"):
        return 2
    return 1


def cmd_signup(args) -> int:
    # progress (captcha pre-solve, navigation) is reported through logging
    setup_console_logging()
    return asyncio.run(_signup(args))


def cmd_workflow_run(args) -> int:
    setup_console_logging()

    async def run():
        from .px import ClearanceUnavailableError, solve_signup_clearance
        from .driver import OSFormDriver
        from .workflow import RegistrationWorkflow, generate_password
        from roblox.username import UsernameValidator, find_available
        from browser.manager import BrowserManager
        from fleet.engine import WorkflowEngine, WorkflowState

        conn = connect(args.db)
        runs = WorkflowRunStore(conn)
        registrations = RegistrationStore(conn)
        accounts = AccountStore(conn)

        if not _os_input_ready("workflow"):
            conn.close()
            return 1

        dry_run = getattr(args, "dry_run", False)
        # only the `resume` subcommand carries a run id
        resume_id = getattr(args, "resume", None)
        profile_name = getattr(args, "profile", None)
        profile_dir = None
        if resume_id:
            run_record = await runs.get_run(resume_id)
            if run_record is None:
                print(f"workflow run {resume_id} not found")
                conn.close()
                return 1
            reg_id = run_record.get("ref_id")
            record = registrations.get(reg_id)
            if record is None:
                print(f"registration {reg_id} for run {resume_id} not found")
                conn.close()
                return 1
            username = record["username"]
            # the password typed into the form on the first attempt
            password = record.get("password") or generate_password()
            print(f"resuming run #{resume_id} (registration #{reg_id}: {username})")
            # the browser that was parked is gone and every step needs a
            # live page again: the flow restarts from the top with the
            # same identity instead of "continuing" on a blank tab
            steps = {name: {"status": "pending", "attempts": 0, "error": "", "at": 0.0}
                     for name in run_record.get("steps", {})}
            await runs.set_steps(resume_id, steps)
        else:
            check = await find_available(UsernameValidator(), max_attempts=15)
            username = check.username
            password = generate_password()
            reg_id = registrations.create(username, password=password)
            # a rehearsal is named as one, so it is never mistaken for a real run
            run_id = await runs.create_run(
                f"{args.name} (dry-run)" if dry_run else args.name, ref_id=reg_id)
            print(f"workflow run #{run_id}: username {username}")

        if profile_name:
            # the run's browser keeps a persistent profile: whatever it
            # leaves behind (cookies, storage) is there for the next open.
            # Checked before anything is paid for.
            from browser.exceptions import UnknownProfileError
            from browser.profiles import ProfileStore

            try:
                with ProfileStore() as profiles:
                    profile = profiles.get(profile_name)
            except UnknownProfileError as exc:
                print(f"[workflow] {exc} Create it first: "
                      f"python -m fleet sessions create {profile_name}")
                conn.close()
                return 1
            if profile.kind != "live":
                # simulated time lives in test profiles; live workflows never do
                print(f"[workflow] profile {profile_name!r} is a test profile: live "
                      "workflows run in live profiles only")
                conn.close()
                return 1
            profile_dir = profile.path

        if dry_run:
            # rehearsal only: no captcha spend, no proxy traffic, no account
            print("[workflow] dry-run: form is filled and Sign Up is never clicked "
                  "(captcha pre-solve skipped)")
            preflight = None
        else:
            try:
                preflight = await solve_signup_clearance()
            except ClearanceUnavailableError as exc:
                _report_no_clearance("workflow", exc)
                await runs.set_status(resume_id or run_id, WorkflowState.FAILED,
                                      blocked_reason=str(exc))
                conn.close()
                return 1

        # with a profile only that profile's browser is started (no shared
        # one), and the profile is claimed for the time of the run
        async with _workflow_browser(profile_name, profile_dir) as manager:
            session_kwargs = {}
            if preflight:
                session_kwargs["proxy"] = preflight["proxy"]
                session_kwargs["user_agent"] = preflight["user_agent"]
            if profile_dir:
                session = await manager.persistent_session(profile_dir, **session_kwargs)
                with ProfileStore() as profiles:
                    profiles.record_open(profiles.get(profile_name), reason="workflow")
            else:
                session = await manager.new_session(**session_kwargs)
            driver = OSFormDriver(session.pages[0] if session.pages
                                  else await session.new_page())
            if preflight:
                await session.context.add_cookies(preflight["cookies"])
                print("[workflow] PX clearance seeded before navigation")
            print(f"[workflow] browser as the site sees it: "
                  f"{await _session_facts(driver.page)}")
            ctx = {
                "driver": driver,
                "username": username,
                "password": password,
                "stores": {"registrations": registrations, "accounts": accounts},
                "reg_id": reg_id,
                "dry_run": dry_run,
            }
            engine = WorkflowEngine(runs)
            spec = build_signup_workflow(dry_run=dry_run)
            run_id = resume_id or run_id
            status = await engine.execute(run_id, spec, ctx)
            if status == "blocked" and resume_id:
                # resuming means someone is at the keyboard now: keep the
                # window open for the press-and-hold, then carry on
                hold_timeout_s = getattr(args, "hold_timeout", 300.0)
                print(f"[workflow] YOUR TURN: press and hold the button "
                      f"(waiting up to {hold_timeout_s:.0f}s)")
                if await driver.wait_challenge_cleared(hold_timeout_s):
                    status = await engine.execute(run_id, spec, ctx)
            print(f"workflow status: {status}")
            if status == "completed":
                if not dry_run:
                    await _confirm_session(session, "workflow")
            else:
                # say which step stopped the run and why, right here (first
                # line only - the engine already logged the full text)
                run = await runs.get_run(run_id)
                for name, step in run["steps"].items():
                    if step["status"] in ("failed", "blocked") and step.get("error"):
                        print(f"[workflow] step {name}: {step['error'].splitlines()[0]}")
                await _save_debug_shot(driver.page, f"workflow_{status}")
        conn.close()
        return 0 if status == "completed" else (2 if status == "blocked" else 1)

    return asyncio.run(run())


def cmd_workflow_resume(args) -> int:
    args.name = "signup"
    args.resume = args.id
    return cmd_workflow_run(args)


def cmd_workflow_status(args) -> int:
    conn = connect(args.db)
    runs = WorkflowRunStore(conn)
    if args.id:
        run = asyncio.run(runs.get_run(int(args.id)))
        if run is None:
            print(f"workflow run {args.id} not found")
            conn.close()
            return 1
        print(f"#{run['id']} {run['name']} status={run['status']} "
              f"step={run['current_step'] or '-'}")
        if run["blocked_reason"]:
            print(f"  blocked: {run['blocked_reason']}")
        for name, st in run["steps"].items():
            print(f"  {name:<22} {st['status']:<8} attempts={st['attempts']}")
    else:
        for run in asyncio.run(runs.list_runs(args.status or None)):
            print(f"  #{run['id']} {run['name']:<10} {run['status']:<10} "
                  f"step={run['current_step'] or '-'}")
    conn.close()
    return 0


def cmd_acceptance(args) -> int:
    """Measure the workflow on the bundled local test site.

    Real browsers and the real workflow engine, but nothing but 127.0.0.1:
    the result says what the tool does on a site it controls, not what any
    other site allows.
    """
    import json
    import shutil
    import tempfile

    from browser.acceptance import crash_in_subprocess, format_suite, run_acceptance_suite
    from browser.profiles import ProfileStore

    try:
        ages = tuple(float(part) for part in args.ages.split(",") if part.strip())
    except ValueError:
        print(f"acceptance: --ages must be days, like 1,30,90,365 (got {args.ages!r})",
              file=sys.stderr)
        return 2
    if args.repeat < 1:
        print("acceptance: --repeat must be 1 or more", file=sys.stderr)
        return 2
    if args.work:
        work = Path(args.work)
        work.mkdir(parents=True, exist_ok=True)
        keep = True
    else:
        work = Path(tempfile.mkdtemp(prefix="toolintheworks-acceptance-"))
        keep = args.keep
    print(f"Working directory: {work}" + ("" if keep else " (removed afterwards)"))

    async def measure():
        conn = connect(str(work / "runs.db"))
        try:
            with ProfileStore(work / "profiles") as store:
                return await run_acceptance_suite(
                    store, run_store=WorkflowRunStore(conn), db_path=str(work / "runs.db"),
                    login_min_age_s=args.gate, ages=ages, repeat=args.repeat,
                    headless=not args.headed,
                    crash_command=None if args.no_crash else crash_in_subprocess,
                    say=lambda line: print(line, flush=True))
        finally:
            conn.close()

    try:
        results = asyncio.run(measure())
    except Exception as exc:
        print(f"acceptance: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    finally:
        if not keep:
            shutil.rmtree(work, ignore_errors=True)
    print(format_suite(results))
    if args.json:
        Path(args.json).write_text(json.dumps(results, indent=2), encoding="utf-8")
        print(f"Every run's measurements: {args.json}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="app", description="Application layer CLI.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    accounts_parser = subparsers.add_parser("accounts", help="Account records.")
    accounts_sub = accounts_parser.add_subparsers(dest="action", required=True)
    accounts_list_p = accounts_sub.add_parser("list", help="List accounts.")
    accounts_list_p.add_argument("--db", default="app.db")
    export_p = accounts_sub.add_parser("export", help="Export accounts.")
    export_p.add_argument("--format", choices=["json", "csv"], default="json")
    export_p.add_argument("--include-secrets", action="store_true",
                          help="Include passwords (default: masked).")
    export_p.add_argument("--out", default=None, help="Write to file instead of stdout.")
    export_p.add_argument("--db", default="app.db")

    registrations_parser = subparsers.add_parser("registrations", help="Registration records.")
    registrations_sub = registrations_parser.add_subparsers(dest="action", required=True)
    show_p = registrations_sub.add_parser("show", help="Show a registration or active list.")
    show_p.add_argument("id", nargs="?", default=None)
    show_p.add_argument("--db", default="app.db")

    config_parser = subparsers.add_parser("config", help="Persisted settings.")
    config_sub = config_parser.add_subparsers(dest="action", required=True)
    config_show_p = config_sub.add_parser("show", help="Show settings.")
    config_show_p.add_argument("--db", default="app.db")
    config_set_p = config_sub.add_parser("set", help="Set a setting.")
    config_set_p.add_argument("key")
    config_set_p.add_argument("value")
    config_set_p.add_argument("--db", default="app.db")

    signup_parser = subparsers.add_parser(
        "signup", help="Run one signup (captcha pre-solved when CAPZY_API_KEY "
                       "and PROXY_URL are set)."
    )
    signup_parser.add_argument("--db", default="app.db")
    signup_parser.add_argument("--dry-run", action="store_true",
                               help="Fill the form but skip submit (no account created).")
    signup_parser.add_argument("--hold-timeout", type=float, default=300.0)
    signup_parser.add_argument("--resume", type=int, default=None,
                               help="Resume an existing registration ID (reuse its username).")
    signup_parser.add_argument("--password", default=None,
                               help="Explicit password (default: generated).")
    signup_parser.add_argument("--email-wait", type=float, default=300.0,
                               help="Seconds to watch the inbox for the verification email.")

    workflow_parser = subparsers.add_parser("workflow", help="Workflow engine commands.")
    workflow_sub = workflow_parser.add_subparsers(dest="action", required=True)
    wrun_p = workflow_sub.add_parser("run", help="Start a workflow run.")
    wrun_p.add_argument("name", help="Workflow name (signup).")
    wrun_p.add_argument("--db", default="app.db")
    wrun_p.add_argument("--dry-run", action="store_true",
                        help="Fill the form but never click Sign Up (no account, "
                             "no captcha spend, no proxy traffic).")
    wrun_p.add_argument("--hold-timeout", type=float, default=300.0)
    profile_option = dict(default=None, metavar="NAME",
                          help="Run in a persistent browser profile created with "
                               "`python -m fleet sessions create NAME`: the session "
                               "continues where the last open left it.")
    wrun_p.add_argument("--profile", **profile_option)
    wresume_p = workflow_sub.add_parser(
        "resume", help="Re-run a parked/failed run with the same identity; if the "
                       "press-and-hold appears, waits for you to do it.")
    wresume_p.add_argument("id", type=int)
    wresume_p.add_argument("--db", default="app.db")
    wresume_p.add_argument("--hold-timeout", type=float, default=300.0,
                           help="Seconds to wait for you to complete the press-and-hold.")
    wresume_p.add_argument("--profile", **profile_option)
    wstatus_p = workflow_sub.add_parser("status", help="Show workflow run(s).")
    wstatus_p.add_argument("id", nargs="?", default=None)
    wstatus_p.add_argument("--status", default=None, help="Filter by status.")
    wstatus_p.add_argument("--db", default="app.db")

    acc_p = subparsers.add_parser(
        "acceptance",
        help="Measure the workflow on the bundled local test site (real browsers, "
             "127.0.0.1 only) across fresh, persistent, aged, crashed, damaged and "
             "gated sessions.")
    acc_p.add_argument("--repeat", type=int, default=1,
                       help="How many times to run each repeatable scenario "
                            "(a rate needs more than one run).")
    acc_p.add_argument("--ages", default="1,30,90,365",
                       help="Ages in days at which the signed-in state is restored.")
    acc_p.add_argument("--gate", type=float, default=1.5,
                       help="The site's trust gate in seconds: how old a server session "
                            "must be before it may log in.")
    acc_p.add_argument("--headed", action="store_true", help="Show the browsers.")
    acc_p.add_argument("--no-crash", action="store_true",
                       help="Skip the crash-in-another-process scenario.")
    acc_p.add_argument("--work", default=None,
                       help="Directory for the profiles and the run database "
                            "(default: a temporary one, removed afterwards).")
    acc_p.add_argument("--keep", action="store_true",
                       help="Keep the temporary working directory.")
    acc_p.add_argument("--json", default=None,
                       help="Also write every run's measurements to this file.")

    args = parser.parse_args(argv)
    dispatch = {
        ("accounts", "list"): cmd_accounts_list,
        ("accounts", "export"): cmd_accounts_export,
        ("registrations", "show"): cmd_registrations_show,
        ("config", "show"): cmd_config_show,
        ("config", "set"): cmd_config_set,
        ("workflow", "status"): cmd_workflow_status,
    }
    if args.command == "signup":
        return cmd_signup(args)
    if args.command == "workflow" and args.action == "run":
        return cmd_workflow_run(args)
    if args.command == "workflow" and args.action == "resume":
        return cmd_workflow_resume(args)
    if args.command == "acceptance":
        return cmd_acceptance(args)
    handler = dispatch.get((args.command, getattr(args, "action", None)))
    if handler is None:
        parser.print_usage()
        return 1
    return handler(args)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
