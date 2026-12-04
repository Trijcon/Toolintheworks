"""Tests for the OS-level form driver.

No browser, display or OS input is involved. The page is a fake that answers
the driver's scripts the way the signup page would, and pyautogui/pyperclip
are replaced by strict stand-ins that offer ONLY what the real modules
offer. The workflow steps from app.signup_flow run against the REAL driver
here: that seam is where the looser fakes elsewhere (``set_birthday(*args)``,
"every step returns True") hid two bugs that only surfaced on the VPS - a
birthday passed in the wrong order, and a keyboard call on the clipboard
module.
"""

import asyncio
import re

import pytest

from app.driver import OSFormDriver, check_os_input
from app.signup_flow import (
    step_birthday,
    step_open_form,
    step_gender,
    step_human_verification,
    step_password,
    step_submit,
    step_username,
    step_validate,
)

SIGNUP_URL = "https://www.roblox.com/createaccount"
HOME_URL = "https://www.roblox.com/"

FULL_MONTHS = ["January", "February", "March", "April", "May", "June", "July",
               "August", "September", "October", "November", "December"]
SHORT_MONTHS = [name[:4] if name == "September" else name[:3] for name in FULL_MONTHS]
DAYS = [(str(n), str(n)) for n in range(1, 32)]
YEARS = [(str(y), str(y)) for y in range(2026, 1899, -1)]

USERNAME, PASSWORD = "#signup-username", "input[type=password]"


# -- fakes --------------------------------------------------------------------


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


SUBMIT, SUBMIT_GENERIC = "#signup-button", 'button[type="submit"]'


class FakeSignupPage:
    """Just enough of a Playwright page for the driver's evaluate() scripts.

    ``fields``   selector -> current value of a text input
    ``visible``  selectors currently in the viewport (the driver clicks by
                 screen position, so only these can be reached)
    ``button``   label of the submit button; None = missing or still disabled
    ``on_submit``  what the site does when Sign Up / Continue is activated
    """

    def __init__(self, selects=(), fields=(), visible=()):
        self.url = SIGNUP_URL
        self.text = ""                       # document.innerText
        self.error_texts: list[str] = []     # visible error-looking leaf texts
        self.button: str | None = "Sign Up"
        self.button_enables_after = None     # polls before an enabled button appears
        self.buttons = {SUBMIT, SUBMIT_GENERIC}
        self.on_submit = None
        self.on_enter = None                 # what Enter does (multi-step form)
        self.selects = [FakeSelect(options) for options in selects]
        self.fields = {selector: "" for selector in fields}
        self.visible = set(visible)
        self.pointed_at = None               # selector under the mouse pointer
        self.focused = None                  # selector with keyboard focus
        self.clicks: list[str | None] = []
        self.focus_fallbacks: list[str] = []  # programmatic focus() calls
        self.goto_waits: list[str] = []       # wait_until of each navigation
        self.goto_error_once = None           # raise this on the next goto

    def locator(self, selector):
        return FakeLocator(self.selects[_nth(selector)])

    async def select_option(self, selector, value=None, index=None, label=None):
        select = self.selects[_nth(selector)]
        select.selected = next(o for o in select.options if (
            (value is not None and o["value"] == value)
            or (index is not None and o["index"] == index)
            or (label is not None and o["label"] == label)))

    async def goto(self, url, wait_until="load"):
        self.goto_waits.append(wait_until)
        if self.goto_error_once is not None:
            self.goto_error_once, error = None, self.goto_error_once
            raise error
        self.url = url

    async def wait_for_load_state(self, state=None, timeout=None):
        return None

    async def query_selector(self, selector):
        return object() if selector in self.visible else None

    async def wait_for_selector(self, selector, state=None, timeout=None):
        if selector not in self.visible:
            raise AssertionError(f"{selector} never became visible")

    async def evaluate(self, script: str, arg=None):
        if "window.screenX" in script:                 # _visible_coords(selector)
            self.pointed_at = arg
            return {"x": 640, "y": 400} if arg in self.visible else None
        if "el.focus()" in script:                     # _focus_fallback(selector)
            if arg in self.fields and arg in self.visible:
                self.focused = arg
                self.focus_fallbacks.append(arg)
                return True
            return False
        if ".focus()" in script:                       # programmatic focus()
            self.focused = USERNAME
            return None
        if "document.activeElement" in script:         # _has_focus(selector)
            return self.focused == arg
        if "new RegExp(pattern" in script:             # _clickable([selector, pattern])
            selector, pattern = arg
            if self.button_enables_after is not None:
                self.button_enables_after -= 1
                if self.button_enables_after <= 0:
                    self.button, self.button_enables_after = "Sign Up", None
            return (self.button is not None and selector in self.buttons
                    and re.search(pattern, self.button, re.I) is not None)
        if ".some(" in script and "input[type=password]" in script:   # _password_on_screen
            return PASSWORD in self.visible
        if "b.click()" in script:                      # page-side click fallback
            if self.button is None:
                return None
            self.site_reacts_to_submit()
            return "page click"
        found = re.search(r"querySelectorAll\('([^']+)'\)", script)
        if found and "el.value" in script:             # value read back after a paste
            return self.fields.get(found.group(1))
        if "verify you're human" in script:
            return "press and hold" in self.text.lower() \
                or "verify you're human" in self.text.lower()
        if "childElementCount === 0" in script:
            return list(self.error_texts)
        raise AssertionError(f"unexpected script: {script[:60]}")

    # what the OS does to the page
    def os_click(self):
        self.clicks.append(self.pointed_at)
        self.focused = self.pointed_at if self.pointed_at in self.visible else None
        if self.pointed_at in self.buttons and self.button is not None:
            self.site_reacts_to_submit()

    def site_reacts_to_submit(self):
        if self.on_submit is not None:
            self.on_submit()

    def os_paste(self, text: str):
        if self.focused in self.fields:
            self.fields[self.focused] = text

    def os_key(self, key: str):
        if key == "enter" and self.on_enter is not None:
            self.on_enter()


PYAUTOGUI_API = {"size", "moveTo", "click", "hotkey", "press"}
PYPERCLIP_API = {"copy", "paste"}          # the real module has no hotkey()


class StrictFake:
    """Stands in for a module: only names in ``allowed`` exist (as in the
    real module) and every call is recorded in ``calls``."""

    def __init__(self, module_name, allowed, behaviour=None):
        self.module_name = module_name
        self._allowed = allowed
        self.behaviour = behaviour or {}
        self.calls = []

    def __getattr__(self, name):
        if name not in self._allowed:
            raise AttributeError(
                f"module {self.module_name!r} has no attribute {name!r}")
        return self.behaviour.get(name, lambda *a, **k: None)


def _raising(exc):
    def raise_( *args, **kwargs):
        raise exc

    return raise_


class FakeOs:
    """pyautogui + pyperclip stand-ins wired to a fake page."""

    def __init__(self, monkeypatch):
        self.page: FakeSignupPage | None = None
        self.clipboard = {"text": ""}
        self.gui = StrictFake("pyautogui", PYAUTOGUI_API, behaviour={
            "size": lambda: (1280, 1024),
            "moveTo": lambda x, y, duration=0: None,
            "click": self._click, "hotkey": self._hotkey, "press": self._press,
        })
        self.clip = StrictFake("pyperclip", PYPERCLIP_API, behaviour={
            "copy": self._copy, "paste": lambda: self.clipboard["text"]})
        monkeypatch.setattr("app.driver._pa", lambda: self.gui)
        monkeypatch.setattr("app.driver._pc", lambda: self.clip)

    def fail(self, fake: StrictFake, name: str, exc: Exception) -> None:
        fake.behaviour[name] = _raising(exc)

    def called(self, fake: StrictFake, name: str) -> list[tuple]:
        return [args for called, args in fake.calls if called == name]

    def _copy(self, text):
        self.clip.calls.append(("copy", (text,)))
        self.clipboard["text"] = text

    def _click(self):
        self.gui.calls.append(("click", ()))
        if self.page is not None:
            self.page.os_click()

    def _hotkey(self, *keys):
        self.gui.calls.append(("hotkey", keys))
        if keys == ("ctrl", "v") and self.page is not None:
            self.page.os_paste(self.clipboard["text"])

    def _press(self, key):
        self.gui.calls.append(("press", (key,)))
        if self.page is not None:
            self.page.os_key(key)


@pytest.fixture
def no_sleep(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda seconds: None)


@pytest.fixture
def fake_os(monkeypatch, no_sleep):
    return FakeOs(monkeypatch)


@pytest.fixture
def fast_async_sleep(monkeypatch):
    async def sleep(seconds):
        return None

    monkeypatch.setattr("asyncio.sleep", sleep)


# -- helpers ------------------------------------------------------------------


def birthday_page(month_options, day_options=None, year_options=None) -> FakeSignupPage:
    """A signup page whose three <select>s offer the given (label, value) pairs."""
    return FakeSignupPage(selects=[
        month_options,
        day_options or [("Day", "")] + DAYS,
        year_options or [("Year", "")] + YEARS,
    ])


def signup_form(fields=(USERNAME, PASSWORD),
                visible=(USERNAME, PASSWORD, "#FemaleButton", SUBMIT)) -> FakeSignupPage:
    """The signup form as the driver finds it, with the usual birthday wording."""
    page = birthday_page([("Month", "")] + list(zip(FULL_MONTHS, SHORT_MONTHS)))
    page.fields = {selector: "" for selector in fields}
    page.visible = set(visible)
    return page


def picked(page: FakeSignupPage) -> list[dict | None]:
    return [select.selected for select in page.selects]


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


# -- the workflow steps against the REAL driver -------------------------------


FILL_STEPS = (step_birthday, step_username, step_password, step_gender)


def test_open_form_does_not_wait_for_slow_assets(fake_os, fast_async_sleep):
    """Through a residential proxy the load event can take a minute, and the
    pre-solve's clearance rotates about every 60 s: the first real VPS run
    reached Sign Up 67 s after the solve. The form is used as soon as it is
    on screen; a failed navigation is retried."""
    page = signup_form()
    page.goto_error_once = RuntimeError("Page.goto: Timeout 30000ms exceeded.")

    assert asyncio.run(step_open_form({"driver": OSFormDriver(page)})).succeeded

    assert page.goto_waits == ["domcontentloaded", "domcontentloaded"]
    assert page.url == SIGNUP_URL


def test_open_form_gives_up_after_three_navigation_failures(fake_os, fast_async_sleep, capsys):
    page = signup_form()
    page.goto = _always_failing_navigation()

    result = asyncio.run(step_open_form({"driver": OSFormDriver(page)}))

    assert not result.succeeded and not result.is_permanent     # worth a retry later
    assert "signup page did not load after 3 attempts" in result.error
    assert "Timeout" in capsys.readouterr().out                 # each attempt is reported


def _always_failing_navigation():
    calls = []

    async def goto(url, wait_until="load"):
        calls.append(wait_until)
        raise RuntimeError("Page.goto: Timeout 30000ms exceeded.")

    return goto


def test_signup_steps_fill_the_form_through_the_real_driver(fake_os):
    """Each value must land in its own control. The first VPS rehearsal
    searched the MONTH dropdown for '15': the step passed month/day/year to a
    driver method that expected year/month/day."""
    page = signup_form()
    fake_os.page = page
    ctx = {"driver": OSFormDriver(page), "username": "swiftwizardtwo63",
           "password": "S3cretPassw0rd!"}

    results = [asyncio.run(step(ctx)) for step in FILL_STEPS]

    assert [r.error for r in results if not r.succeeded] == []
    assert [s["value"] for s in picked(page)] == ["Jan", "15", "1995"]
    assert page.fields == {USERNAME: "swiftwizardtwo63", PASSWORD: "S3cretPassw0rd!"}
    # clipboard carries the text, the keyboard pastes it - one paste per field
    assert fake_os.called(fake_os.clip, "copy") == [("swiftwizardtwo63",), ("S3cretPassw0rd!",)]
    assert fake_os.called(fake_os.gui, "hotkey") == [("ctrl", "v"), ("ctrl", "v")]
    assert page.clicks[-1] == "#FemaleButton"


def test_username_step_reports_a_paste_that_did_not_land(fake_os, fast_async_sleep):
    page = signup_form()
    fake_os.page = page
    page.os_paste = lambda text: None                      # the paste types nothing
    ctx = {"driver": OSFormDriver(page), "username": "swiftwizardtwo63"}

    result = asyncio.run(step_username(ctx))

    assert not result.succeeded and not result.is_permanent          # transient: worth a retry
    assert result.error == "username paste did not land"


def test_paste_refocuses_the_field_when_the_click_did_not_take_focus(fake_os):
    """A real click can land without taking focus (an overlay, a hidden A/B
    template). The walk that works then focuses the visible node directly."""
    page = signup_form()
    fake_os.page = page
    page.os_click = lambda: None                            # click lands, focus does not
    ctx = {"driver": OSFormDriver(page), "username": "swiftwizardtwo63"}

    assert asyncio.run(step_username(ctx)).succeeded

    assert page.focus_fallbacks == [USERNAME]
    assert page.fields[USERNAME] == "swiftwizardtwo63"


def test_password_step_advances_a_multi_step_form_through_the_real_driver(fake_os, fast_async_sleep):
    """Roblox's other variant reveals the password only after Enter."""
    page = signup_form(fields=(USERNAME, PASSWORD), visible=(USERNAME, "#FemaleButton"))
    page.on_enter = lambda: page.visible.add(PASSWORD)
    fake_os.page = page
    ctx = {"driver": OSFormDriver(page), "username": "swiftwizardtwo63",
           "password": "S3cretPassw0rd!"}

    results = [asyncio.run(step(ctx))
               for step in (step_birthday, step_username, step_password)]

    assert [r.error for r in results if not r.succeeded] == []
    assert fake_os.called(fake_os.gui, "press") == [("enter",)]
    assert page.fields == {USERNAME: "swiftwizardtwo63", PASSWORD: "S3cretPassw0rd!"}


def test_password_step_falls_back_to_the_continue_button(fake_os, fast_async_sleep):
    """When Enter does not advance the multi-step form, the walk that works
    clicks Continue with the mouse."""
    page = signup_form(fields=(USERNAME, PASSWORD),
                       visible=(USERNAME, "#FemaleButton", SUBMIT_GENERIC))
    page.button = "Continue"
    page.on_submit = lambda: page.visible.add(PASSWORD)
    fake_os.page = page
    ctx = {"driver": OSFormDriver(page), "username": "swiftwizardtwo63",
           "password": "S3cretPassw0rd!"}

    results = [asyncio.run(step(ctx))
               for step in (step_birthday, step_username, step_password)]

    assert [r.error for r in results if not r.succeeded] == []
    assert fake_os.called(fake_os.gui, "press") == [("enter",)]      # Enter is tried first
    assert SUBMIT_GENERIC in page.clicks
    assert page.fields[PASSWORD] == "S3cretPassw0rd!"


def test_submit_clicks_sign_up_with_the_real_mouse_then_waits_for_the_reaction(fake_os):
    page = signup_form()
    fake_os.page = page
    page.on_submit = lambda: setattr(page, "url", HOME_URL)
    ctx = {"driver": OSFormDriver(page)}

    assert asyncio.run(step_submit(ctx)).succeeded
    verification = asyncio.run(step_human_verification(ctx))
    gate = asyncio.run(step_validate(ctx))

    assert SUBMIT in page.clicks                       # a real click, not a page-side one
    assert fake_os.called(fake_os.gui, "click") == [()]
    assert verification.succeeded and gate.succeeded
    assert ctx["outcome"]["outcome"] == "submitted"


def test_submit_waits_for_sign_up_to_become_enabled(fake_os, fast_async_sleep):
    page = signup_form()
    fake_os.page = page
    page.button, page.button_enables_after = None, 3     # disabled until the form is complete
    page.on_submit = lambda: setattr(page, "url", HOME_URL)
    ctx = {"driver": OSFormDriver(page)}

    assert asyncio.run(step_submit(ctx)).succeeded
    assert SUBMIT in page.clicks


def test_press_and_hold_after_submit_parks_through_the_real_driver(fake_os):
    page = signup_form()
    fake_os.page = page
    page.on_submit = lambda: setattr(page, "text", "Press and hold")
    ctx = {"driver": OSFormDriver(page), "outcome_timeout_s": 1.0}

    assert asyncio.run(step_submit(ctx)).succeeded
    verification = asyncio.run(step_human_verification(ctx))
    gate = asyncio.run(step_validate(ctx))

    assert verification.is_blocked
    assert not gate.succeeded                              # nothing reaches record_account


def test_submit_falls_back_to_a_page_click_when_the_button_is_off_screen(fake_os):
    page = signup_form(visible=(USERNAME, PASSWORD, "#FemaleButton"))
    fake_os.page = page
    page.on_submit = lambda: setattr(page, "url", HOME_URL)
    ctx = {"driver": OSFormDriver(page)}

    assert asyncio.run(step_submit(ctx)).succeeded
    assert asyncio.run(step_human_verification(ctx)).succeeded
    assert SUBMIT not in page.clicks


def test_sign_up_button_that_stays_disabled_is_transient(fake_os, fast_async_sleep):
    page = signup_form()
    fake_os.page = page
    page.button = None
    ctx = {"driver": OSFormDriver(page)}

    result = asyncio.run(step_submit(ctx))

    assert not result.succeeded and not result.is_permanent
    assert result.error == "Sign Up button never enabled"
    assert page.clicks == []                        # nothing was clicked


# -- birthday dropdowns -------------------------------------------------------


def test_birthday_with_full_month_names():
    page = birthday_page([("Month", "")] + list(zip(FULL_MONTHS, SHORT_MONTHS)))

    asyncio.run(OSFormDriver(page).set_birthday("September", "15", "1995"))

    assert picked(page) == [
        {"index": 9, "label": "September", "value": "Sept", "disabled": False},
        {"index": 15, "label": "15", "value": "15", "disabled": False},
        {"index": 32, "label": "1995", "value": "1995", "disabled": False},   # 2026-1899
    ]


def test_birthday_with_abbreviated_month_names():
    page = birthday_page([("Month", "")] + [(m, m) for m in SHORT_MONTHS])

    asyncio.run(OSFormDriver(page).set_birthday("Jan", "15", "1995"))

    assert [s["value"] for s in picked(page)] == ["Jan", "15", "1995"]


def test_birthday_with_numbered_months():
    page = birthday_page([("Month", "")] + [(f"{n:02d}", str(n)) for n in range(1, 13)])

    asyncio.run(OSFormDriver(page).set_birthday("December", "1", "2001"))

    assert [s["value"] for s in picked(page)] == ["12", "1", "2001"]


def test_birthday_defaults_are_an_adult_date():
    page = birthday_page([("Month", "")] + list(zip(FULL_MONTHS, SHORT_MONTHS)))

    asyncio.run(OSFormDriver(page).set_birthday())

    assert [s["value"] for s in picked(page)] == ["Jan", "15", "1995"]


@pytest.mark.parametrize("placeholder", [[], [("Mes", "")]])
def test_birthday_on_a_page_in_another_language_falls_back_to_position(placeholder):
    """Nothing matches by wording, but a 12-entry list in calendar order
    still has the right month at the right position."""
    spanish = ["Enero", "Febrero", "Marzo", "Abril", "Mayo", "Junio", "Julio",
               "Agosto", "Septiembre", "Octubre", "Noviembre", "Diciembre"]
    page = birthday_page(placeholder + [(m, "") for m in spanish])

    asyncio.run(OSFormDriver(page).set_birthday("June", "15", "1995"))

    assert [s["label"] for s in picked(page)] == ["Junio", "15", "1995"]


def test_birthday_day_falls_back_to_position_too():
    words = [f"day-{n}" for n in range(1, 32)]
    page = birthday_page([("Month", "")] + list(zip(FULL_MONTHS, SHORT_MONTHS)),
                         day_options=[("Day", "")] + [(w, "") for w in words])

    asyncio.run(OSFormDriver(page).set_birthday("March", "7", "1995"))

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
        asyncio.run(OSFormDriver(page).set_birthday("Brumaire", "15", "1995"))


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


def test_check_os_input_passes_when_display_and_clipboard_work(fake_os):
    assert check_os_input() == (1280, 1024)   # the display size, for the log line

    (copied,), = fake_os.called(fake_os.clip, "copy")
    assert copied.startswith("tw-")            # a real round-trip with a marker


def test_check_os_input_names_a_missing_display(fake_os):
    fake_os.fail(fake_os.gui, "size", RuntimeError("Can't connect to display"))
    with pytest.raises(RuntimeError, match="display.*xvfb-run"):
        check_os_input()


def test_check_os_input_names_a_broken_clipboard(fake_os):
    fake_os.fail(fake_os.clip, "copy", RuntimeError("No copy/paste mechanisms found!"))
    with pytest.raises(RuntimeError, match="clipboard.*xclip"):
        check_os_input()


def test_check_os_input_rejects_a_clipboard_that_returns_other_text(fake_os):
    fake_os.clip.behaviour["paste"] = lambda: "stale text"
    with pytest.raises(RuntimeError, match="round-trip"):
        check_os_input()
