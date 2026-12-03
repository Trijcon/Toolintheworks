"""Entry point for the two supported commands:

    python main.py test      # launch, navigate to Roblox, print the URL, shut down
    python main.py browser   # open Roblox visibly and keep it open until Ctrl+C

No signup or login automation lives here, and no Roblox credentials are
required for either command.
"""

import argparse
import asyncio
import logging

from browser.exceptions import BrowserError
from browser.manager import BrowserManager
from config import load_browser_config
from logger import setup_logger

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
    args = parser.parse_args(argv)

    try:
        if args.command == "test":
            asyncio.run(test_flow())
        elif args.command == "browser":
            asyncio.run(browser_flow())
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
