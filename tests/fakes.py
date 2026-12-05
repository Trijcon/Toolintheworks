"""In-memory fakes mimicking playwright.async_api objects.

The fakes reproduce just enough of the real API surface (launch, new_context,
new_page, goto, close, is_connected, is_closed, set_default_navigation_timeout)
to exercise BrowserManager and Session without launching a real browser or
needing network access.
"""

from __future__ import annotations

from playwright.async_api import Error as PlaywrightError


class FakeAPIResponse:
    def __init__(self, status: int = 401, payload: dict | None = None):
        self.status = status
        self._payload = payload if payload is not None else {}

    async def json(self) -> dict:
        return self._payload


class FakeRequestContext:
    """Fake of the context's HTTP request API.

    ``response`` may be a single FakeAPIResponse (returned forever) or a
    list, which is consumed in order - the last one sticks.
    """

    def __init__(self, response: FakeAPIResponse | list[FakeAPIResponse] | None = None):
        self.calls: list[str] = []
        self.script = list(response) if isinstance(response, list) else None
        self.response = response if isinstance(response, FakeAPIResponse) else FakeAPIResponse()

    async def get(self, url: str) -> FakeAPIResponse:
        self.calls.append(url)
        if self.script:
            self.response = self.script.pop(0)
        return self.response


class FakeClock:
    """Fake of page.clock (Playwright's Clock API)."""

    def __init__(self, page: "FakePage"):
        self.page = page
        self.installs: list = []      # the ``time`` of every install()

    async def install(self, time=None) -> None:
        self.installs.append(time)


class FakePage:
    def __init__(self, context: FakeContext):
        self.context = context
        self.url = "about:blank"
        self.is_open = True
        self.default_navigation_timeout: int | None = None
        self.goto_calls: list[tuple[str, str]] = []
        self.goto_error: Exception | None = None
        self.fill_calls: list[tuple[str, str]] = []
        self.click_calls: list[str] = []
        self.press_calls: list[tuple[str, str]] = []
        self.evaluate_calls: list[tuple[str, object]] = []
        # Return value for evaluate() calls (scripts are not executed in fakes).
        self.evaluate_return: object = False
        # Selector -> FakeElement or None; lets tests script query_selector.
        self.elements: dict[str, "FakeElement | None"] = {}
        self.title_text = "Fake Page"
        self.screenshots: list[str] = []
        # Playwright's Clock API; a test may set this to None to stand for
        # a Playwright too old to have it.
        self.clock: FakeClock | None = FakeClock(self)
        self._listeners: dict[str, list] = {}
        self.routes: list[tuple[str, object]] = []

    def set_default_navigation_timeout(self, timeout_ms: int) -> None:
        self.default_navigation_timeout = timeout_ms

    def on(self, event: str, handler) -> None:
        self._listeners.setdefault(event, []).append(handler)

    def remove_listener(self, event: str, handler) -> None:
        if handler in self._listeners.get(event, []):
            self._listeners[event].remove(handler)

    def listeners(self, event: str) -> list:
        """The handlers currently listening for ``event``."""
        return list(self._listeners.get(event, []))

    def emit(self, event: str, payload) -> None:
        """Deliver ``payload`` to the handlers listening for ``event``."""
        for handler in list(self._listeners.get(event, [])):
            handler(payload)

    async def title(self) -> str:
        return self.title_text

    async def route(self, url: str, handler) -> None:
        self.routes.append((url, handler))

    async def unroute(self, url: str, handler=None) -> None:
        self.routes = [entry for entry in self.routes
                       if entry[0] != url or (handler is not None and entry[1] is not handler)]

    async def screenshot(self, path: str | None = None) -> None:
        self.screenshots.append(path)

    async def goto(self, url: str, wait_until: str = "load", timeout: int | None = None) -> None:
        self.goto_calls.append((url, wait_until))
        if self.context.closed or not self.context.browser_ref.connected:
            raise PlaywrightError("Target page, context or browser has been closed")
        if self.goto_error is not None:
            raise self.goto_error
        self.url = url

    async def fill(self, selector: str, value: str) -> None:
        self.fill_calls.append((selector, value))

    async def click(self, selector: str) -> None:
        self.click_calls.append(selector)

    async def press(self, selector: str, key: str) -> None:
        self.press_calls.append((selector, key))

    async def evaluate(self, script: str, arg: object | None = None):
        self.evaluate_calls.append((script, arg))
        return self.evaluate_return

    async def query_selector(self, selector: str):
        return self.elements.get(selector)

    async def query_selector_all(self, selector: str) -> list:
        element = self.elements.get(selector)
        return [element] if element is not None else []

    async def close(self) -> None:
        self.is_open = False


class FakeElement:
    def __init__(self, text: str = ""):
        self.text = text
        self.clicked = False

    async def text_content(self) -> str:
        return self.text

    async def click(self) -> None:
        self.clicked = True


class FakeContext:
    def __init__(self, browser: FakeBrowser):
        self.browser_ref = browser
        self.closed = False
        self.pages: list[FakePage] = []
        self.close_calls = 0
        self.new_page_error: Exception | None = None
        self.init_kwargs: dict = {}
        self.storage_state_paths: list[str | None] = []
        # Cookies added through add_cookies(); a persistent-context fake
        # may also start with some. (Not named ``cookies``: that is the method.)
        self.cookie_jar: list[dict] = []
        self.add_cookies_calls: list[dict] = []
        # API responses default to 401 (not logged in); tests may override.
        default = getattr(browser, "default_api_response", None) if browser else None
        self.request = FakeRequestContext(default)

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

    async def cookies(self, urls=None) -> list[dict]:
        return [dict(cookie) for cookie in self.cookie_jar]

    async def add_cookies(self, cookies: list[dict]) -> None:
        self.add_cookies_calls.extend(dict(cookie) for cookie in cookies)
        self.cookie_jar.extend(dict(cookie) for cookie in cookies)

    async def storage_state(self, path: str | None = None) -> dict:
        # the path is recorded, not written: tests pass names like "saved.json"
        self.storage_state_paths.append(path)
        return {"cookies": self.cookie_jar or [{"name": "fake", "value": "1"}], "origins": []}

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
        self.persistent_calls: list[tuple[str, dict]] = []
        self.persistent_contexts: list[FakeContext] = []
        # Exceptions raised by the next launches, one per entry, in order
        # (an empty list means "use launch_error").
        self.launch_script: list = []
        # What ``window.sessionReport()`` returns for a profile directory:
        # becomes the page's evaluate_return for that user_data_dir.
        self.persistent_reports: dict = {}
        # Pre-seeds FakeRequestContext responses for contexts created by
        # this driver (used by CLI tests before a context is reachable).
        self.default_api_response: FakeAPIResponse | None = None

    async def launch(self, **kwargs) -> FakeBrowser:
        self.launch_kwargs.append(kwargs)
        if self.launch_error is not None:
            raise self.launch_error
        browser = FakeBrowser(self, kwargs.get("headless", False))
        browser.default_api_response = self.default_api_response
        self.launched.append(browser)
        return browser

    async def launch_persistent_context(self, user_data_dir: str, **kwargs) -> FakeContext:
        """Mirror Playwright: its own browser, one page already open, the
        launch options on the context."""
        self.persistent_calls.append((user_data_dir, dict(kwargs)))
        if self.launch_script:
            error = self.launch_script.pop(0)
        else:
            error = self.launch_error
        if error is not None:
            raise error
        context = FakeContext(FakeBrowser(self, kwargs.get("headless", False)))
        context.user_data_dir = user_data_dir
        context.init_kwargs = {"user_data_dir": user_data_dir, **kwargs}
        page = FakePage(context)
        if user_data_dir in self.persistent_reports:
            page.evaluate_return = self.persistent_reports[user_data_dir]
        context.pages.append(page)
        self.persistent_contexts.append(context)
        return context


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
        context.init_kwargs = kwargs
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
