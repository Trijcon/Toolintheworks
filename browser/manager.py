
from playwright.async_api import async_playwright

from .session import Session
from .exceptions import (
    BrowserLaunchError,
    UnsupportedBrowserError,
)


class BrowserManager:
    """Owns Playwright, the browser, and all created sessions."""

    SUPPORTED_BROWSERS = ("chromium", "firefox", "webkit")

    def __init__(
        self,
        headless: bool = False,
        timeout_ms: int = 30000,
        browser_type: str = "chromium",
    ):
        if browser_type not in self.SUPPORTED_BROWSERS:
            raise UnsupportedBrowserError(
                f"Unsupported browser: {browser_type}"
            )

        self.headless = headless
        self.timeout_ms = timeout_ms
        self.browser_type = browser_type

        self.playwright = None
        self.browser = None
        self.sessions = []

    async def __aenter__(self):
        await self.start()
        return self

    async def __aexit__(self, exc_type, exc_value, traceback):
        await self.stop()
        return False

    async def start(self):
        """Start Playwright and launch the selected browser."""

        if self.browser is not None:
            return

        try:
            self.playwright = await async_playwright().start()

            browser_launcher = getattr(
                self.playwright,
                self.browser_type,
            )

            self.browser = await browser_launcher.launch(
                headless=self.headless,
                timeout=self.timeout_ms,
            )

        except Exception as exc:
            await self.stop()
            raise BrowserLaunchError(
                f"Could not launch {self.browser_type}."
            ) from exc

    async def new_session(self):
        """Create an isolated browser session."""

        if self.browser is None:
            raise BrowserLaunchError("Browser is not running.")

        try:
            context = await self.browser.new_context()
            session = Session(context, self.timeout_ms)
            self.sessions.append(session)
            return session

        except Exception as exc:
            raise BrowserLaunchError(
                "Could not create browser session."
            ) from exc

    async def stop(self):
        """Close sessions, browser, and Playwright."""

        for session in reversed(self.sessions):
            try:
                await session.close()
            except Exception:
                pass

        self.sessions.clear()

        if self.browser is not None:
            try:
                await self.browser.close()
            finally:
                self.browser = None

        if self.playwright is not None:
            try:
                await self.playwright.stop()
            finally:
                self.playwright = None

    @property
    def is_running(self):
        return self.browser is not None and self.browser.is_connected()
