
import asyncio
import sys

from browser.session import open_browser
from logger import setup_logger


async def main():
    logger = setup_logger()

    if len(sys.argv) < 2:
        print("Usage: python main.py [test]")
        return

    command = sys.argv[1].lower()

    if command != "test":
        print(f"Unknown command: {command}")
        return

    playwright = None
    browser = None

    try:
        logger.info("Starting browser test")

        playwright, browser, page = await open_browser()

        logger.info("Browser opened successfully")
        logger.info("Current URL: %s", page.url)

        print("Browser opened successfully!")
        print("Current page:", page.url)

        await page.wait_for_timeout(5000)

    except Exception:
        logger.exception("Browser test failed")
        print("Something went wrong. Check roblox_tool.log.")

    finally:
        if browser:
            await browser.close()

        if playwright:
            await playwright.stop()

        logger.info("Browser session ended")


if __name__ == "__main__":
    asyncio.run(main())
