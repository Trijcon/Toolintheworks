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


class FakeSelect:
    """A <select>: its options are (label, value) pairs."""

    def __init__(self, options):
        self.options = [{"index": i, "label": label, "value": value, "disabled": False}
                        for i, (label, value) in enumerate(options)]
        self.selected = None


class FakeLocator:
    def __init__(self, select):
        self.select = select

    async def evaluate(self, script, arg=None):
        return list(self.select.options)


def _nth(selector: str) -> int:
    """'select >> nth=2' -> 2 (the driver addresses the birthday dropdowns by position)."""
    return int(selector.rsplit("nth=", 1)[1])


class FakeSignupPage:
    """Just enough of a Playwright page for OSFormDriver's evaluate() scripts."""

    def __init__(self, selects=()):
        self.url = SIGNUP_URL
        self.text = ""                       # document.innerText
        self.error_texts: list[str] = []     # visible error-looking leaf texts
        self.button: str | None = "Sign Up"  # Sign Up button label, None = none
        self.scripts: list[str] = []
        self.after_submit = None             # callable run right after a click
        self.selects = [FakeSelect(options) for options in selects]

    def locator(self, selector):
        return FakeLocator(self.selects[_nth(selector)])

    async def select_option(self, selector, value=None, index=None, label=None):
        select = self.selects[_nth(selector)]
        select.selected = next(o for o in select.options if (
            (value is not None and o["value"] == value)
            or (index is not None and o["index"] == index)
            or (label is not None and o["label"] == label)))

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
    assert check_os_input() == (1280, 1024)   # the display size, for the log line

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


# -- birthday dropdowns -------------------------------------------------------

FULL_MONTHS = ["January", "February", "March", "April", "May", "June", "July",
               "August", "September", "October", "November", "December"]
SHORT_MONTHS = [name[:4] if name == "September" else name[:3] for name in FULL_MONTHS]
DAYS = [(str(n), str(n)) for n in range(1, 32)]
YEARS = [(str(y), str(y)) for y in range(2026, 1899, -1)]


def birthday_page(month_options, day_options=None, year_options=None) -> FakeSignupPage:
    """A signup page whose three <select>s offer the given (label, value) pairs."""
    return FakeSignupPage(selects=[
        month_options,
        day_options or [("Day", "")] + DAYS,
        year_options or [("Year", "")] + YEARS,
    ])


def picked(page: FakeSignupPage) -> list[dict | None]:
    return [select.selected for select in page.selects]


def test_birthday_with_full_month_names():
    """The wording seen on the user's own PC."""
    page = birthday_page([("Month", "")] + list(zip(FULL_MONTHS, SHORT_MONTHS)))

    asyncio.run(OSFormDriver(page).set_birthday("1995", "September", "15"))

    assert picked(page) == [
        {"index": 9, "label": "September", "value": "Sept", "disabled": False},
        {"index": 15, "label": "15", "value": "15", "disabled": False},
        {"index": 32, "label": "1995", "value": "1995", "disabled": False},   # 2026-1899
    ]


def test_birthday_with_abbreviated_month_names():
    """The wording that made the first VPS rehearsal fail ("did not find some options")."""
    page = birthday_page([("Month", "")] + [(m, m) for m in SHORT_MONTHS])

    asyncio.run(OSFormDriver(page).set_birthday("1995", "Jan", "15"))

    assert [s["value"] for s in picked(page)] == ["Jan", "15", "1995"]


def test_birthday_with_numbered_months():
    page = birthday_page([("Month", "")] + [(f"{n:02d}", str(n)) for n in range(1, 13)])

    asyncio.run(OSFormDriver(page).set_birthday("2001", "December", "1"))

    assert [s["value"] for s in picked(page)] == ["12", "1", "2001"]


@pytest.mark.parametrize("placeholder", [[], [("Mes", "")]])
def test_birthday_on_a_page_in_another_language_falls_back_to_position(placeholder):
    """Nothing matches by wording, but a 12-entry list in calendar order
    still has the right month at the right position."""
    spanish = ["Enero", "Febrero", "Marzo", "Abril", "Mayo", "Junio", "Julio",
               "Agosto", "Septiembre", "Octubre", "Noviembre", "Diciembre"]
    page = birthday_page(placeholder + [(m, "") for m in spanish])

    asyncio.run(OSFormDriver(page).set_birthday("1995", "June", "15"))

    assert [s["label"] for s in picked(page)] == ["Junio", "15", "1995"]


def test_birthday_day_falls_back_to_position_too():
    words = [f"day-{n}" for n in range(1, 32)]
    page = birthday_page([("Month", "")] + list(zip(FULL_MONTHS, SHORT_MONTHS)),
                         day_options=[("Day", "")] + [(w, "") for w in words])

    asyncio.run(OSFormDriver(page).set_birthday("1995", "March", "7"))

    assert picked(page)[1]["label"] == "day-7"


def test_birthday_error_lists_what_the_dropdown_offers():
    page = birthday_page([("Month", ""), ("Alpha", "a"), ("Beta", "b")])

    with pytest.raises(RuntimeError) as excinfo:
        asyncio.run(OSFormDriver(page).set_birthday())

    assert "month dropdown has no option for the requested date" in str(excinfo.value)
    assert "it offers: Month, Alpha, Beta" in str(excinfo.value)      # no 30 s mystery
    assert picked(page) == [None, None, None]                        # nothing half-set


def test_birthday_rejects_an_unknown_month():
    page = birthday_page([("Month", "")] + list(zip(FULL_MONTHS, SHORT_MONTHS)))

    with pytest.raises(ValueError, match="unknown month"):
        asyncio.run(OSFormDriver(page).set_birthday("1995", "Brumaire", "15"))
