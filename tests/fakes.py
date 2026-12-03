"""In-memory fakes mimicking playwright.async_api objects.

The fakes reproduce just enough of the real API surface (launch, new_context,
new_page, goto, close, is_connected, is_closed, set_default_navigation_timeout)
to exercise BrowserManager and Session without launching a real browser or
needing network access.
"""

from __future__ import annotations

from playwright.async_api import Error as PlaywrightError


class FakePage:
    def __init__(self, context: FakeContext):
        self.context = context
        self.url = "about:blank"
        self.is_open = True
        self.default_navigation_timeout: int | None = None
        self.goto_calls: list[tuple[str, str]] = []
        self.goto_error: Exception | None = None

    def set_default_navigation_timeout(self, timeout_ms: int) -> None:
        self.default_navigation_timeout = timeout_ms

    async def goto(self, url: str, wait_until: str = "load", timeout: int | None = None) -> None:
        self.goto_calls.append((url, wait_until))
        if self.context.closed or not self.context.browser_ref.connected:
            raise PlaywrightError("Target page, context or browser has been closed")
        if self.goto_error is not None:
            raise self.goto_error
        self.url = url

    async def close(self) -> None:
        self.is_open = False


class FakeContext:
    def __init__(self, browser: FakeBrowser):
        self.browser_ref = browser
        self.closed = False
        self.pages: list[FakePage] = []
        self.close_calls = 0
        self.new_page_error: Exception | None = None

    @property
    def browser(self):
        """Mirror Playwright: a closed context reports no owning browser."""
        return None if self.closed else self.browser_ref

    def is_closed(self) -> bool:
        return self.closed

    async def new_page(self) -> FakePage:
        if self.closed:
            raise PlaywrightError("Context has been closed")
        if self.new_page_error is not None:
            raise self.new_page_error
        page = FakePage(self)
        self.pages.append(page)
        return page

    async def close(self) -> None:
        self.close_calls += 1
        self.closed = True
        for page in self.pages:
            page.is_open = False


class FakeBrowserType:
    def __init__(self, playwright: FakePlaywright, name: str):
        self._playwright = playwright
        self.name = name
        self.launch_kwargs: list[dict] = []
        self.launch_error: Exception | None = None
        self.launched: list[FakeBrowser] = []

    async def launch(self, **kwargs) -> FakeBrowser:
        self.launch_kwargs.append(kwargs)
        if self.launch_error is not None:
            raise self.launch_error
        browser = FakeBrowser(self, kwargs.get("headless", False))
        self.launched.append(browser)
        return browser


class FakeBrowser:
    def __init__(self, driver: FakeBrowserType, headless: bool):
        self.driver = driver
        self.headless = headless
        self.contexts: list[FakeContext] = []
        self.connected = True
        self.close_calls = 0

    def is_connected(self) -> bool:
        return self.connected

    async def new_context(self, **kwargs) -> FakeContext:
        if not self.connected:
            raise PlaywrightError("Browser has been closed")
        context = FakeContext(self)
        self.contexts.append(context)
        return context

    async def close(self) -> None:
        self.close_calls += 1
        self.connected = False
        for context in self.contexts:
            await context.close()


class FakePlaywright:
    def __init__(self):
        self.stop_calls = 0
        self.chromium = FakeBrowserType(self, "chromium")
        self.firefox = FakeBrowserType(self, "firefox")
        self.webkit = FakeBrowserType(self, "webkit")

    async def stop(self) -> None:
        self.stop_calls += 1


class FakePlaywrightHandle:
    """Mimics the object returned by async_playwright() before .start()."""

    def __init__(self):
        self.playwright = FakePlaywright()

    async def start(self) -> FakePlaywright:
        return self.playwright


def make_browser_with_context() -> tuple[FakeBrowser, FakeContext]:
    """Convenience helper: a fake browser that already owns one context."""
    browser = FakeBrowser(None, headless=True)
    context = FakeContext(browser)
    browser.contexts.append(context)
    return browser, context
