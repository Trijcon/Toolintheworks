"""Tests for the OS-level form driver's post-submit reaction and preflight.

The page is a fake whose ``evaluate`` answers the driver's scripts the way
the real signup page would (challenge text, error-looking text, buttons).
No browser, display, or OS input is involved.
"""

import asyncio

import pytest

from app.driver import OSFormDriver, check_os_input

SIGNUP_URL = "https://www.roblox.com/createaccount"
HOME_URL = "https://www.roblox.com/"


class FakeSignupPage:
    """Just enough of a Playwright page for OSFormDriver's evaluate() scripts."""

    def __init__(self):
        self.url = SIGNUP_URL
        self.text = ""                       # document.innerText
        self.error_texts: list[str] = []     # visible error-looking leaf texts
        self.button: str | None = "Sign Up"  # Sign Up button label, None = none
        self.scripts: list[str] = []
        self.after_submit = None             # callable run right after a click

    async def evaluate(self, script: str, arg=None):
        self.scripts.append(script)
        if "verify you're human" in script:
            return "press and hold" in self.text.lower() \
                or "verify you're human" in self.text.lower()
        if "childElementCount === 0" in script:
            return list(self.error_texts)
        if "querySelectorAll('button')" in script:
            if self.after_submit is not None:
                self.after_submit, hook = None, self.after_submit
                hook()
            return self.button
        raise AssertionError(f"unexpected script: {script[:60]}")


def settle_after_polls(page: FakeSignupPage, polls: int, change) -> None:
    """Apply ``change`` once the driver has polled the page ``polls`` times."""
    seen = {"n": 0}
    original = page.evaluate

    async def evaluate(script, arg=None):
        if "verify you're human" in script:
            seen["n"] += 1
            if seen["n"] == polls:
                change()
        return await original(script, arg)

    page.evaluate = evaluate


# -- wait_outcome -------------------------------------------------------------


def test_leaving_the_form_is_submitted_even_if_the_destination_has_error_text():
    page = FakeSignupPage()
    driver = OSFormDriver(page)
    page.url = HOME_URL
    page.error_texts = ["Error"]           # destination page copy, not feedback
    assert asyncio.run(driver.wait_outcome(1.0)) == {
        "outcome": "submitted", "url": HOME_URL, "errors": []}


@pytest.mark.parametrize("url", ["about:blank", "https://example.com/", "chrome-error://chromewebdata/"])
def test_a_page_that_never_reached_or_left_the_site_proves_nothing(url):
    """A resumed run starts on a blank tab: that must never read as success."""
    page = FakeSignupPage()
    driver = OSFormDriver(page)
    page.url = url
    assert asyncio.run(driver.wait_outcome(0.0))["outcome"] == "unknown"


def test_press_and_hold_modal_is_a_challenge():
    page = FakeSignupPage()
    driver = OSFormDriver(page)
    page.text = "Verify you're human\nHold the button to confirm you're human"
    assert asyncio.run(driver.wait_outcome(1.0))["outcome"] == "challenge"


def test_new_error_text_is_an_error():
    page = FakeSignupPage()
    driver = OSFormDriver(page)
    page.error_texts = ["Already have an account?"]        # idle page copy
    assert asyncio.run(driver.submit()) is True
    page.error_texts = page.error_texts + ["Username is already in use"]
    outcome = asyncio.run(driver.wait_outcome(1.0))
    assert outcome["outcome"] == "error"
    assert outcome["errors"] == ["Username is already in use"]   # new text only


def test_idle_page_copy_is_not_mistaken_for_an_error():
    """The same error-looking text before and after Sign Up is not feedback."""
    page = FakeSignupPage()
    driver = OSFormDriver(page)
    page.error_texts = ["Already have an account?", "Error"]
    assert asyncio.run(driver.submit()) is True
    assert asyncio.run(driver.wait_outcome(0.0))["outcome"] == "unknown"


def test_no_reaction_before_the_timeout_is_unknown_never_success():
    page = FakeSignupPage()
    driver = OSFormDriver(page)
    assert asyncio.run(driver.submit()) is True
    outcome = asyncio.run(driver.wait_outcome(0.0))
    assert outcome["outcome"] == "unknown"
    assert outcome["url"] == SIGNUP_URL


def test_waits_for_a_slow_reaction():
    page = FakeSignupPage()
    driver = OSFormDriver(page)
    assert asyncio.run(driver.submit()) is True

    def navigate():
        page.url = HOME_URL

    settle_after_polls(page, 3, navigate)
    assert asyncio.run(driver.wait_outcome(5.0))["outcome"] == "submitted"


def test_errors_before_submit_are_all_reported():
    """Before submit() there is no baseline, so everything visible counts."""
    page = FakeSignupPage()
    driver = OSFormDriver(page)
    page.error_texts = ["Error"]
    assert asyncio.run(driver.form_errors()) == ["Error"]


# -- check_os_input -----------------------------------------------------------


@pytest.fixture
def no_sleep(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda seconds: None)


@pytest.fixture
def fake_os(monkeypatch):
    """Replace pyautogui/pyperclip with controllable stand-ins."""
    from types import SimpleNamespace

    clipboard = {"text": ""}
    os_input = SimpleNamespace(
        size_failure=None,
        copy_failure=None,
        paste=lambda: clipboard["text"],
        calls=[],
    )

    def size():
        if os_input.size_failure:
            raise os_input.size_failure
        return (1280, 1024)

    def copy(text):
        if os_input.copy_failure:
            raise os_input.copy_failure
        clipboard["text"] = text
        os_input.calls.append(text)

    monkeypatch.setattr("app.driver._pa", lambda: SimpleNamespace(size=size))
    # paste() is resolved per call so a test can swap os_input.paste later
    monkeypatch.setattr("app.driver._pc", lambda: SimpleNamespace(
        copy=copy, paste=lambda: os_input.paste()))
    return os_input


def test_check_os_input_passes_when_display_and_clipboard_work(fake_os, no_sleep):
    check_os_input()          # raises nothing

    assert fake_os.calls and fake_os.calls[0].startswith("tw-")   # a real round-trip


def test_check_os_input_names_a_missing_display(fake_os, no_sleep):
    fake_os.size_failure = RuntimeError("Can't connect to display")
    with pytest.raises(RuntimeError, match="display.*xvfb-run"):
        check_os_input()


def test_check_os_input_names_a_broken_clipboard(fake_os, no_sleep):
    fake_os.copy_failure = RuntimeError("No copy/paste mechanisms found!")
    with pytest.raises(RuntimeError, match="clipboard.*xclip"):
        check_os_input()


def test_check_os_input_rejects_a_clipboard_that_returns_other_text(fake_os, no_sleep):
    fake_os.paste = lambda: "stale text"
    with pytest.raises(RuntimeError, match="round-trip"):
        check_os_input()
