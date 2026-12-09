"""Session management: one Session owns one browser context.
WIP
BrowserManager creates the context and hands it to the Session. Pages created
through the session live inside that context, and closing the session closes
exactly its own context - never a context belonging to another session.
"""

import logging
from urllib.parse import urlparse

from playwright.async_api import BrowserContext, Page
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from .exceptions import (
    ContextClosedError,
    InvalidURLError,
    NavigationError,
    NavigationTimeoutError,
)

logger = logging.getLogger(__name__)

VALID_SCHEMES = ("http", "https")


class Session:
    """Manages one isolated browser context and its pages."""

    def __init__(
        self,
        context: BrowserContext,
        timeout_ms: int = 30000,
    ):
        if not isinstance(timeout_ms, int) or timeout_ms <= 0:
            raise ValueError(f"timeout_ms must be a positive integer, got {timeout_ms!r}.")
        self.context = context
        self.timeout_ms = timeout_ms
        self._pages: list[Page] = []
        self._closed = False

    @property
    def pages(self) -> tuple[Page, ...]:
        """Pages created by this session, in creation order."""
        return tuple(self._pages)

    @property
    def is_closed(self) -> bool:
        return self._closed or self.context.is_closed()

    def adopt(self, page: Page) -> Page:
        """Start tracking a page that already exists in this context.

        A persistent context (``BrowserManager.persistent_session``) opens
        with one page; adopting it makes ``pages`` and ``navigate`` use
        that page instead of opening a second one.
        """
        if self.is_closed:
            raise ContextClosedError("Session is closed.")
        page.set_default_navigation_timeout(self.timeout_ms)
        if page not in self._pages:
            self._pages.append(page)
        return page

    async def new_page(self) -> Page:
        """Create a new page inside this session's own context.

        The configured navigation timeout is applied to the page.
        """
        if self.is_closed:
            raise ContextClosedError("Session is closed.")

        try:
            page = await self.context.new_page()
        except PlaywrightError as exc:
            raise ContextClosedError(
                "Unable to create page. Context may be closed."
            ) from exc

        page.set_default_navigation_timeout(self.timeout_ms)
        self._pages.append(page)
        logger.info("Page created (%d open in this session).", len(self._pages))
        return page

    async def navigate(
        self,
        url: str,
        page: Page | None = None,
        wait_until: str = "domcontentloaded",
    ) -> Page:
        """Navigate an existing page or create a new one; the page stays open.

        Args:
            url: Absolute http(s) URL to navigate to.
            page: An existing page (from this session) to reuse. A new page is
                created when omitted.
            wait_until: Playwright lifecycle event to wait for. The default
                "domcontentloaded" is fast; "networkidle" also works but is
                unreliable on sites that stream constant network traffic.

        Raises:
            InvalidURLError: ``url`` is not an absolute http(s) URL.
            NavigationTimeoutError: navigation exceeded the session timeout.
            NavigationError: any other navigation failure.
            ContextClosedError: the session's context is closed.
        """
        _validate_url(url)

        if self.is_closed:
            raise ContextClosedError("Session is closed.")

        if page is None:
            page = await self.new_page()

        try:
            await page.goto(
                url,
                wait_until=wait_until,
                timeout=self.timeout_ms,
            )
        except PlaywrightTimeoutError as exc:
            raise NavigationTimeoutError(
                f"Navigation timed out: {url}"
            ) from exc

        except PlaywrightError as exc:
            raise NavigationError(
                f"Navigation failed: {url}"
            ) from exc

        logger.info("Navigated to %s", url)
        return page

    async def close(self) -> None:
        """Close this session's own context. Idempotent.

        Pages are closed implicitly with their context.
        """
        if self._closed:
            return
        self._closed = True
        try:
            if not self.context.is_closed():
                await self.context.close()
        except PlaywrightError as exc:
            logger.warning("Error while closing session context: %s", exc)
            return
        logger.info("Session context closed.")

    async def storage_state(self, path: str | None = None) -> dict:
        """Return this session's cookies/origins, optionally saving to ``path``.

        The saved state can be passed to ``BrowserManager.new_session`` via
        ``storage_state=`` to resume an authenticated session. It contains
        session cookies - treat any file it is saved to as a secret.
        """
        return await self.context.storage_state(path=path)


def _validate_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in VALID_SCHEMES or not parsed.netloc:
        raise InvalidURLError(
            f"Invalid URL {url!r}: expected an absolute http(s) URL."
        )
