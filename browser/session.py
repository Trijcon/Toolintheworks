
from playwright.async_api import async_playwright


async def open_browser(url="https://www.roblox.com"):
    """
    Launch Chromium and navigate to a website.

    Returns the Playwright instance, browser, and page.
    """

    playwright = await async_playwright().start()

    browser = await playwright.chromium.launch(
        headless=False
    )

    page = await browser.new_page()

    await page.goto(
        url,
        wait_until="domcontentloaded",
        timeout=30000,
    )

    return playwright, browser, page
