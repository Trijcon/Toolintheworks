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
        shared: bool = True,
    ):
        """``shared=False`` is for a manager that will only open persistent
        profiles (:meth:`persistent_session`): entering it then starts no
        browser of its own."""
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
        self.shared = shared

        self.playwright: Playwright | None = None
        self.browser: Browser | None = None
        self.sessions: list[Session] = []

    @property
    def is_running(self) -> bool:
        return self.browser is not None and self.browser.is_connected()

    async def __aenter__(self) -> "BrowserManager":
        if self.shared:
            await self.start()
        else:
            await self._start_playwright()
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

        await self._start_playwright()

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

    async def _start_playwright(self) -> None:
        """Start the Playwright driver once; every browser opened through
        this manager (the shared one and persistent profiles) uses it."""
        if self.playwright is not None:
            return
        try:
            self.playwright = await async_playwright().start()
        except Exception as exc:
            raise BrowserLaunchError("Could not start Playwright.") from exc
        logger.info("Playwright started.")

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

    async def persistent_session(self, user_data_dir: str, **context_kwargs) -> Session:
        """Launch a browser that keeps its state in ``user_data_dir``.

        Unlike :meth:`new_session`, this is its own browser process, and
        its profile directory survives being closed: cookies, local
        storage, cache and history are there again on the next call with
        the same directory, so a session simply continues. One directory
        can be open in only one browser at a time.

        Keyword arguments are forwarded to
        ``BrowserType.launch_persistent_context`` (for example
        ``viewport={"width": 1280, "height": 720}``). The context's
        initial page becomes the session's first page.
        """
        if not user_data_dir:
            raise ValueError("user_data_dir must be a path.")
        await self._start_playwright()

        browser_launcher: BrowserType = getattr(self.playwright, self.browser_type)
        try:
            context = await browser_launcher.launch_persistent_context(
                user_data_dir,
                headless=self.headless,
                timeout=self.timeout_ms,
                **context_kwargs,
            )
            session = Session(context, self.timeout_ms)
        except Exception as exc:
            if self.browser is None and not self.sessions:
                # nothing else uses this Playwright instance: do not leak it
                await self.stop()
            raise BrowserLaunchError(
                f"Could not launch {self.browser_type} on profile {user_data_dir}."
            ) from exc
        for page in context.pages:
            session.adopt(page)

        self.sessions.append(session)
        logger.info("%s launched on profile %s (headless=%s).",
                    self.browser_type, user_data_dir, self.headless)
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
