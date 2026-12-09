"""Entry point for the supported commands:

    python main.py test      # launch, navigate to Roblox, print the URL, shut down
    python main.py browser   # open Roblox visibly and keep it open until Ctrl+C
    python main.py login     # log in (ROBLOX_USERNAME/EMAIL + ROBLOX_PASSWORD) and save the session

No signup automation lives here. Credentials are required only for `login`.
"""

import argparse
import asyncio
import logging
from pathlib import Path

from browser.exceptions import BrowserError
from browser.manager import BrowserManager
from config import load_browser_config, load_credentials
from logger import setup_logger
from roblox.auth import DEFAULT_STATE_PATH, is_logged_in, login, save_login_state
from roblox.exceptions import LoginError

logger = logging.getLogger(__name__)

ROBLOX_URL = "https://www.roblox.com/"


async def test_flow() -> None:
    """Launch a browser, navigate to Roblox, print the URL, and shut down."""
    config = load_browser_config()
    logger.info(
        "Starting browser test: type=%s headless=%s timeout=%sms",
        config.browser_type,
        config.headless,
        config.timeout_ms,
    )

    async with BrowserManager(
        headless=config.headless,
        timeout_ms=config.timeout_ms,
        browser_type=config.browser_type,
    ) as manager:
        session = await manager.new_session()
        page = await session.navigate(ROBLOX_URL)
        print("Browser opened successfully!")
        print("Current page:", page.url)

    logger.info("Browser test finished.")


async def browser_flow() -> None:
    """Open Roblox in a visible browser window and keep it open until Ctrl+C."""
    config = load_browser_config()
    logger.info(
        "Opening browser: type=%s timeout=%sms (Ctrl+C to exit)",
        config.browser_type,
        config.timeout_ms,
    )

    # The browser command is for interactive use, so it always runs with a
    # visible window regardless of BROWSER_HEADLESS.
    async with BrowserManager(
        headless=False,
        timeout_ms=config.timeout_ms,
        browser_type=config.browser_type,
    ) as manager:
        session = await manager.new_session()
        await session.navigate(ROBLOX_URL)
        print("Browser is open. Press Ctrl+C to close it and exit.")
        await asyncio.Event().wait()  # sleeps until interrupted


async def login_flow() -> None:
    """Log in to Roblox and persist the session state for future launches."""
    credentials = load_credentials()
    identity = credentials.username or credentials.email
    if not identity or not credentials.password:
        raise LoginError(
            "Login needs an identity and a password: set ROBLOX_USERNAME "
            "(or ROBLOX_EMAIL) and ROBLOX_PASSWORD in .env."
        )
    if not Path(DEFAULT_STATE_PATH).exists():
        logger.info("No saved state found at %s; starting a fresh login.", DEFAULT_STATE_PATH)

    config = load_browser_config()
    async with BrowserManager(
        headless=config.headless,
        timeout_ms=config.timeout_ms,
        browser_type=config.browser_type,
    ) as manager:
        # Resume from saved cookies when possible; Playwright ignores a
        # missing file only if we don't pass it, hence the existence check.
        storage_state = DEFAULT_STATE_PATH if Path(DEFAULT_STATE_PATH).exists() else None
        if storage_state:
            logger.info("Trying saved state from %s first.", storage_state)
        session = await manager.new_session(storage_state=storage_state)

        existing = await is_logged_in(session)
        if existing is not None:
            await save_login_state(session, DEFAULT_STATE_PATH)
            print(f"Already logged in as {existing.username} (id {existing.user_id}).")
            return

        result = await login(session, identity, credentials.password)
        await save_login_state(session, DEFAULT_STATE_PATH)
        print(f"Logged in as {result.username} (id {result.user_id}).")
        print(f"Session state saved to {DEFAULT_STATE_PATH}.")


def main(argv: list[str] | None = None) -> int:
    setup_logger()
    parser = argparse.ArgumentParser(
        description="Browser automation entry point (test and interactive modes)."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser(
        "test", help="Launch a browser, navigate to Roblox, print the URL, and shut down."
    )
    subparsers.add_parser(
        "browser", help="Open Roblox in a visible browser and keep it open until Ctrl+C."
    )
    subparsers.add_parser(
        "login", help="Log in with ROBLOX_USERNAME/EMAIL + ROBLOX_PASSWORD and save the session."
    )
    args = parser.parse_args(argv)

    try:
        if args.command == "test":
            asyncio.run(test_flow())
        elif args.command == "browser":
            asyncio.run(browser_flow())
        elif args.command == "login":
            asyncio.run(login_flow())
    except BrowserError as exc:
        logger.error("Browser test failed: %s", exc)
        return 1
    except KeyboardInterrupt:
        print()
        logger.info("Interrupted by user; shutdown complete.")
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
