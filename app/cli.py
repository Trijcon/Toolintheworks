"""Application CLI: accounts, registrations, settings, signup.

Usage:
    python -m app accounts list
    python -m app accounts export --format json --out accounts.json
    python -m app registrations show [ID]
    python -m app config show / set KEY VALUE
    python -m app signup --dry-run     # fills the form, skips submit
"""

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from .database import connect
from .stores import AccountStore, RegistrationStore, SettingsStore


def _stores(args):
    conn = connect(getattr(args, "db", "app.db"))
    return conn, AccountStore(conn), RegistrationStore(conn), SettingsStore(conn)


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
        out = accounts.export_json()
    else:
        out = accounts.export_csv()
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


def cmd_signup(args) -> int:
    from .driver import OSFormDriver
    from .stores import RegistrationStore as RS
    from .stores import AccountStore as AS
    from .workflow import RegistrationWorkflow
    from roblox.username import UsernameValidator, find_available
    from browser.manager import BrowserManager

    async def run():
        conn = connect(args.db)
        registrations = RS(conn)
        accounts = AS(conn)

        if args.resume:
            # RESUME: reuse the record's username/password; the workflow
            # skips steps that already happened (state-driven).
            record = registrations.get(int(args.resume))
            if record is None:
                print(f"registration {args.resume} not found")
                conn.close()
                return 1
            reg_id = record["id"]
            print(f"resuming registration #{reg_id} ({record['state']}): "
                  f"{record['username']}")
        else:
            check = await find_available(UsernameValidator(), max_attempts=15)
            username = check.username
            reg_id = registrations.create(username)
            print(f"registration #{reg_id}: username {username}")

        async with BrowserManager(headless=False, timeout_ms=30000) as manager:
            session = await manager.new_session()
            driver = OSFormDriver(session.pages[0] if session.pages
                                  else await session.new_page())
            workflow = RegistrationWorkflow(
                registrations, accounts, driver,
                hold_timeout_s=args.hold_timeout,
                email_wait_s=args.email_wait,
            )
            state = await workflow.run(reg_id, dry_run=args.dry_run)
            print(f"final state: {state}")
        conn.close()
        return 0

    return asyncio.run(run())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="app", description="Application layer CLI.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    accounts_parser = subparsers.add_parser("accounts", help="Account records.")
    accounts_sub = accounts_parser.add_subparsers(dest="action", required=True)
    accounts_list_p = accounts_sub.add_parser("list", help="List accounts.")
    accounts_list_p.add_argument("--db", default="app.db")
    export_p = accounts_sub.add_parser("export", help="Export accounts.")
    export_p.add_argument("--format", choices=["json", "csv"], default="json")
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
        "signup", help="Run an interactive signup (human does the press-and-hold)."
    )
    signup_parser.add_argument("--db", default="app.db")
    signup_parser.add_argument("--dry-run", action="store_true",
                               help="Fill the form but skip submit (no account created).")
    signup_parser.add_argument("--hold-timeout", type=float, default=300.0)
    signup_parser.add_argument("--resume", type=int, default=None,
                               help="Resume an existing registration ID (reuse its username).")
    signup_parser.add_argument("--email-wait", type=float, default=300.0,
                               help="Seconds to watch the inbox for the verification email.")

    args = parser.parse_args(argv)
    dispatch = {
        ("accounts", "list"): cmd_accounts_list,
        ("accounts", "export"): cmd_accounts_export,
        ("registrations", "show"): cmd_registrations_show,
        ("config", "show"): cmd_config_show,
        ("config", "set"): cmd_config_set,
        ("signup", None): cmd_signup,
    }
    handler = dispatch.get((args.command, getattr(args, "action", None)))
    if handler is None:
        parser.print_usage()
        return 1
    return handler(args)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
