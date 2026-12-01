
from playwright.async_api import BrowserContext, Page
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from .exceptions import (
    ContextClosedError,
    NavigationError,
    NavigationTimeoutError,
)


class Session:
    """Manages one isolated browser context and its pages."""

    def __init__(
        self,
        context: BrowserContext,
        timeout_ms: int = 30000,
    ):
        self.context = context
        self.timeout_ms = timeout_ms
        self._closed = False

    async def new_page(self) -> Page:
        """Create a new page inside this session."""

        if self._closed or self.context.pages is None:
            raise ContextClosedError("Session is closed.")

        try:
            page = await self.context.new_page()
            page.set_default_navigation_timeout(self.timeout_ms)
            return page

        except PlaywrightError as exc:
            raise ContextClosedError(
                "Unable to create page. Context may be closed."
            ) from exc

    async def navigate(
        self,
        url: str,
        page: Page | None = None,
        wait_until: str = "domcontentloaded",
    ) -> Page:
        """Navigate an existing page or create a new one."""

        if self._closed:
            raise ContextClosedError("Session is closed.")

        if page is None:
            page = await self.new_page()

        try:
            await page.goto(
                url,
                wait_until=wait_until,
                timeout=self.timeout_ms,
            )
            return page

        except PlaywrightTimeoutError as exc:
            raise NavigationTimeoutError(
                f"Navigation timed out: {url}"
            ) from exc

        except PlaywrightError as exc:
            raise NavigationError(
                f"Navigation failed: {url}"
            ) from exc

    async def close(self) -> None:
        """Close this session's context."""

        if not self._closed:
            self._closed = True

            if self.context.pages is not None:
                await self.context.close()

    @property
    def is_closed(self) -> bool:
        return self._closed
