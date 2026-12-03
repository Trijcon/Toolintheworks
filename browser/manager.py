"""Playwright lifecycle management.

BrowserManager owns the Playwright instance and the browser process. Every
session it creates is tracked so that stop() can tear everything down
cleanly, even when individual sessions fail to close.
"""

import logging

from playwright.async_api import Browser, BrowserType, Playwright, async_playwright

from .exceptions import BrowserLaunchError, ContextClosedError, UnsupportedBrowserError
from .session import Session

logger = logging.getLogger(__name__)


class BrowserManager:
    """Owns Playwright, the browser, and all created sessions."""

    SUPPORTED_BROWSERS = ("chromium", "firefox", "webkit")

    def __init__(
        self,
        headless: bool = False,
        timeout_ms: int = 30000,
        browser_type: str = "chromium",
    ):
        browser_type = (browser_type or "").strip().lower()
        if browser_type not in self.SUPPORTED_BROWSERS:
            raise UnsupportedBrowserError(
                f"Unsupported browser: {browser_type!r}. "
                f"Supported types: {', '.join(self.SUPPORTED_BROWSERS)}."
            )
        if not isinstance(timeout_ms, int) or timeout_ms <= 0:
            raise ValueError(f"timeout_ms must be a positive integer, got {timeout_ms!r}.")

        self.headless = headless
        self.timeout_ms = timeout_ms
        self.browser_type = browser_type

        self.playwright: Playwright | None = None
        self.browser: Browser | None = None
        self.sessions: list[Session] = []

    @property
    def is_running(self) -> bool:
        return self.browser is not None and self.browser.is_connected()

    async def __aenter__(self) -> "BrowserManager":
        await self.start()
        return self

    async def __aexit__(self, exc_type, exc_value, traceback) -> bool:
        await self.stop()
        return False

    async def start(self) -> None:
        """Start Playwright and launch the selected browser.

        Safe to call repeatedly: a second call while already running does
        nothing, so no second browser or Playwright instance can leak. If the
        browser launch fails, the Playwright instance that was just started is
        shut down again before the error is raised.
        """
        if self.browser is not None:
            logger.debug("start() called while already running; nothing to do.")
            return

        try:
            self.playwright = await async_playwright().start()
        except Exception as exc:
            raise BrowserLaunchError("Could not start Playwright.") from exc
        logger.info("Playwright started.")

        browser_launcher: BrowserType = getattr(self.playwright, self.browser_type)
        try:
            self.browser = await browser_launcher.launch(
                headless=self.headless,
                timeout=self.timeout_ms,
            )
        except Exception as exc:
            # Shut down the Playwright instance we just started so nothing leaks.
            await self.stop()
            raise BrowserLaunchError(
                f"Could not launch {self.browser_type} (headless={self.headless})."
            ) from exc
        logger.info("%s launched (headless=%s).", self.browser_type, self.headless)

    async def new_session(self, **context_kwargs) -> Session:
        """Create an isolated session that owns its own browser context.

        Keyword arguments are forwarded to ``Browser.new_context`` (for
        example ``viewport={"width": 1280, "height": 720}``).
        """
        if not self.is_running:
            raise ContextClosedError("Browser is not running; call start() first.")

        try:
            context = await self.browser.new_context(**context_kwargs)
            session = Session(context, self.timeout_ms)
        except Exception as exc:
            raise ContextClosedError("Could not create browser session.") from exc

        self.sessions.append(session)
        logger.info("New session created (%d tracked).", len(self.sessions))
        return session

    async def stop(self) -> None:
        """Close sessions, browser, and Playwright.

        Safe to call when not started, or multiple times.
        """
        for session in reversed(self.sessions):
            try:
                await session.close()
            except Exception as exc:
                logger.warning("Error while closing session: %s", exc)
        self.sessions.clear()

        if self.browser is not None:
            try:
                await self.browser.close()
            except Exception as exc:
                logger.warning("Error while closing browser: %s", exc)
            else:
                logger.info("Browser closed.")
            finally:
                self.browser = None

        if self.playwright is not None:
            try:
                await self.playwright.stop()
            except Exception as exc:
                logger.warning("Error while stopping Playwright: %s", exc)
            else:
                logger.info("Playwright stopped.")
            finally:
                self.playwright = None
