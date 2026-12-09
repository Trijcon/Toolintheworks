"""OS-level signup form driver: ported from the proven manual-verify walk.

Drives Roblox's signup form with the techniques that survived live
testing: viewport-filtered field targeting, clipboard paste (per-key
input is mangled on some systems), Enter-key step advancement, and
enabled-button detection. After Sign Up it waits for the site's real
reaction (wait_outcome) instead of assuming the click succeeded.
"""

import asyncio
import random
import re
import time

_MONTHS = ("january", "february", "march", "april", "may", "june", "july",
           "august", "september", "october", "november", "december")
_MONTH_PREFIXES = tuple(name[:3] for name in _MONTHS)

# read by page.locator(sel).evaluate(): what a <select> offers
_OPTIONS_JS = """el => Array.from(el.options).map((o, index) => ({
    index, label: (o.label || o.textContent || '').trim(),
    value: o.value, disabled: o.disabled}))"""


def _month_number(month: str) -> int:
    """1..12 for "January", "Jan", "jan", ..."""
    key = month.strip().lower()[:3]
    if key not in _MONTH_PREFIXES:
        raise ValueError(f"unknown month {month!r}")
    return _MONTH_PREFIXES.index(key) + 1


def _month_matches(label: str, value: str, month_no: int) -> bool:
    """January matches "January", "Jan", "JAN", "Sept", "1" and "01"."""
    name = _MONTHS[month_no - 1]
    for text in (label.strip().lower(), value.strip().lower()):
        if 3 <= len(text) <= len(name) and name.startswith(text):
            return True
        if text.isdigit() and int(text) == month_no:
            return True
    return False


def _number_matches(label: str, value: str, number: str) -> bool:
    """15 matches "15", "15th", " 15 " and a zero-padded "015"."""
    for text in (label, value):
        found = re.match(r"\s*(\d+)", text)
        if found and int(found.group(1)) == int(number):
            return True
    return False


def _position_index(count: int, entries: int, position: int) -> int | None:
    """Index of the ``position``-th entry (1-based) in a dropdown of
    ``count`` options, with or without a leading placeholder. None when
    the dropdown does not have the expected shape."""
    if count == entries + 1:
        return position
    if count == entries:
        return position - 1
    return None


def _pa():
    """pyautogui imported lazily: headless machines have no display."""
    import pyautogui

    return pyautogui


def _pc():
    """pyperclip imported lazily for the same reason."""
    import pyperclip

    return pyperclip


def check_os_input() -> tuple[int, int]:
    """Fail fast before a paid solve: OS input + clipboard must work here.

    The form is typed through the OS (pyautogui) and pasted through the
    clipboard (pyperclip), so a missing display or clipboard tool would
    otherwise only surface AFTER the captcha solve was paid for. Returns
    the display size; raises RuntimeError naming the cause.
    """
    try:
        size = _pa().size()
    except Exception as exc:
        raise RuntimeError(
            f"pyautogui cannot control a display here ({type(exc).__name__}: {exc}); "
            "headless servers need one (xvfb-run -a ...)"
        ) from exc
    marker = f"tw-{random.randrange(16 ** 8):08x}"
    for attempt in range(3):
        try:
            _pc().copy(marker)
            time.sleep(0.3)
            if _pc().paste() == marker:
                return size
        except Exception as exc:
            raise RuntimeError(
                f"clipboard does not work on this display ({type(exc).__name__}: {exc}); "
                "install xclip or xsel"
            ) from exc
        if attempt < 2:
            time.sleep(0.5)
    raise RuntimeError("clipboard round-trip failed (paste returned different text)")


class OSFormDriver:
    """Fills Roblox's signup form via real OS input.

    pyautogui/pyperclip are imported lazily inside methods so this module
    can be imported on headless machines (CI) without a display.
    """

    SIGNUP_URL = "https://www.roblox.com/createaccount"
    FORM_PATH = "createaccount"

    def __init__(self, page):
        self.page = page
        self._error_baseline: list[str] | None = None
        self.post_traffic: list = []       # POST responses seen since the last submit
        self._post_listener = False

    # -- helpers -----------------------------------------------------------

    async def _visible_coords(self, sel: str):
        return await self.page.evaluate(
            """(sel) => {
                const els = Array.from(document.querySelectorAll(sel));
                const inViewport = els.filter(e => {
                    const r = e.getBoundingClientRect();
                    if (r.width <= 0 || r.height <= 0) return false;
                    const cx = r.x + r.width / 2, cy = r.y + r.height / 2;
                    if (cx < 0 || cy < 0 || cx > window.innerWidth || cy > window.innerHeight) return false;
                    const s = getComputedStyle(e);
                    return s.display !== 'none' && s.visibility !== 'hidden' && s.opacity !== '0';
                });
                const el = inViewport[0] || els[0];
                if (!el) return null;
                const r = el.getBoundingClientRect();
                const offX = (window.outerWidth - window.innerWidth) / 2;
                const chromeTop = window.outerHeight - window.innerHeight - offX;
                return {x: window.screenX + offX + r.x + r.width / 2,
                        y: window.screenY + chromeTop + r.y + r.height / 2};
            }""",
            sel,
        )

    async def _os_click(self, sel: str, tries: int = 3) -> bool:
        for _ in range(tries):
            pos = await self._visible_coords(sel)
            if not pos:
                await asyncio.sleep(1.0)
                continue
            _pa().moveTo(int(pos["x"]), int(pos["y"]), duration=0.4)
            time.sleep(0.2)
            _pa().click()
            time.sleep(0.3)
            return True
        return False

    async def _has_focus(self, sel: str) -> bool:
        return await self.page.evaluate(
            "(sel) => { const a = document.activeElement;"
            " return !!a && Array.from(document.querySelectorAll(sel)).includes(a); }",
            sel,
        )

    async def _focus_fallback(self, sel: str) -> bool:
        """A click can miss (hidden A/B template, overlay): focus the visible
        node directly, as the walk that works does."""
        return await self.page.evaluate(
            """(sel) => {
                const els = Array.from(document.querySelectorAll(sel));
                const el = els.find(e => e.getBoundingClientRect().width > 0
                                     && e.offsetParent !== null) || els[0];
                if (!el || el.disabled || el.readOnly) return false;
                el.focus();
                return document.activeElement === el;
            }""",
            sel,
        )

    async def _os_paste(self, sel: str, text: str, tries: int = 3) -> bool:
        for _ in range(tries):
            if await self._os_click(sel, tries=1):
                time.sleep(0.2)
                if not await self._has_focus(sel):
                    await self._focus_fallback(sel)
                _pc().copy(text)            # clipboard: pyperclip
                _pa().hotkey("ctrl", "v")   # keys: pyautogui
                time.sleep(0.4)
                value = await self.page.evaluate(
                    f"() => {{ const els = Array.from(document.querySelectorAll('{sel}'));"
                    f" const el = els.find(e => e.getBoundingClientRect().width > 0);"
                    f" return el ? el.value : null; }}"
                )
                if value == text:
                    return True
            await asyncio.sleep(0.8)
        return False

    # -- steps -------------------------------------------------------------

    async def seed_cookies(self, cookies: list) -> None:
        """Seed PX clearance cookies BEFORE navigation (context-level)."""
        await self.page.context.add_cookies(cookies)

    async def open_signup(self, goto=None) -> None:
        """Load the signup form without waiting for every last asset.

        Through a residential proxy the page's "load" event can take a
        minute, while the form is usable seconds after the HTML arrives.
        That matters: the pre-solve's clearance rotates roughly every 60
        seconds, so time between the solve and Sign Up is not free.
        """
        goto = goto or self.page.goto
        for attempt in range(3):
            try:
                await goto(self.SIGNUP_URL, wait_until="domcontentloaded")
                await self.page.wait_for_selector(
                    "#signup-username", state="visible", timeout=30000
                )
                # let the page's scripts finish attaching, but not forever
                try:
                    await self.page.wait_for_load_state("load", timeout=10000)
                except Exception:
                    pass
                return
            except Exception as exc:
                print(f"[driver] navigation attempt {attempt + 1} failed: {exc}")
                await asyncio.sleep(3)
        raise RuntimeError("signup page did not load after 3 attempts")

    async def set_birthday(self, month: str = "January", day: str = "15",
                           year: str = "1995") -> None:
        """Pick month, day and year in the birthday dropdowns, in the order
        the form shows them.

        Roblox may word these options differently per signup variant and
        locale ("January" vs "Jan" vs "1"), so each dropdown is read first
        and matched by meaning rather than by a hard-coded label.
        """
        month_no = _month_number(month)
        picks = (
            ("select >> nth=0", "month",
             lambda label, value: _month_matches(label, value, month_no),
             12, month_no),
            ("select >> nth=1", "day",
             lambda label, value: _number_matches(label, value, day),
             31, int(day)),
            ("select >> nth=2", "year",
             lambda label, value: _number_matches(label, value, year),
             None, None),
        )
        chosen = [await self._pick_option(selector, what, matches, entries, position)
                  for selector, what, matches, entries, position in picks]
        print(f"[driver] birthday set: {' '.join(chosen)}")

    async def _pick_option(self, selector: str, what: str, matches,
                           entries: int | None, position: int | None) -> str:
        """Select the first option ``matches(label, value)`` accepts and
        return its label.

        When nothing matches and the dropdown has exactly ``entries``
        real entries, the ``position``-th one is taken instead: that is
        how a page in another language is still handled. Otherwise the
        error lists what the dropdown does offer.
        """
        options = await self.page.locator(selector).evaluate(_OPTIONS_JS)
        index = next((o["index"] for o in options
                      if not o["disabled"] and matches(o["label"], o["value"])), None)
        if index is None and entries is not None:
            index = _position_index(len(options), entries, position)
        if index is None:
            offered = ", ".join(o["label"] or f"(index {o['index']})" for o in options)
            raise RuntimeError(
                f"{what} dropdown has no option for the requested date; "
                f"it offers: {offered or 'nothing'}")
        option = options[index]
        if option["value"]:
            await self.page.select_option(selector, value=option["value"])
        else:
            await self.page.select_option(selector, index=option["index"])
        return option["label"]

    async def fill_username(self, username: str) -> bool:
        return await self._os_paste("#signup-username", username)

    async def fill_password(self, password: str) -> bool:
        """Single-page variant first. The multi-step variant reveals the
        password only after Enter (or the Continue button) on the username."""
        if await self._password_on_screen():
            return await self._os_paste("input[type=password]", password)
        await self.page.evaluate(
            "() => document.querySelector('#signup-username')?.focus()"
        )
        _pa().press("enter")
        if not await self._wait_password(5.0):
            continue_button = await self._clickable(
                ('button[type="submit"]',), r"continue|sign\s*up")
            if continue_button:
                await self._os_click(continue_button, tries=1)
            if not await self._wait_password(10.0):
                return False
        return await self._os_paste("input[type=password]", password)

    async def _password_on_screen(self) -> bool:
        return await self.page.evaluate(
            """() => Array.from(document.querySelectorAll('input[type=password]'))
                   .some(e => {
                       const r = e.getBoundingClientRect();
                       if (r.width <= 0 || r.height <= 0) return false;
                       const s = getComputedStyle(e);
                       return s.display !== 'none' && s.visibility !== 'hidden';
                   })"""
        )

    async def _wait_password(self, timeout_s: float) -> bool:
        try:
            await self.page.wait_for_selector(
                "input[type=password]", state="visible", timeout=int(timeout_s * 1000))
        except Exception:
            return False
        return True

    async def _clickable(self, selectors: tuple, pattern: str) -> str | None:
        """The first selector naming an enabled control that is on screen and
        whose text matches ``pattern`` (a JS regex source); else None."""
        for sel in selectors:
            found = await self.page.evaluate(
                """([sel, pattern]) => {
                    const re = new RegExp(pattern, 'i');
                    const onScreen = (e) => {
                        if (e.disabled) return false;
                        const r = e.getBoundingClientRect();
                        if (r.width <= 0 || r.height <= 0) return false;
                        const cx = r.x + r.width / 2, cy = r.y + r.height / 2;
                        if (cx < 0 || cy < 0 || cx > window.innerWidth || cy > window.innerHeight) return false;
                        const s = getComputedStyle(e);
                        return s.display !== 'none' && s.visibility !== 'hidden' && s.opacity !== '0';
                    };
                    return Array.from(document.querySelectorAll(sel))
                        .some(e => onScreen(e) && re.test(e.textContent || ''));
                }""",
                [sel, pattern],
            )
            if found:
                return sel
        return None

    async def pick_gender(self) -> None:
        sel = "#FemaleButton" if await self.page.query_selector("#FemaleButton") \
            else "#MaleButton"
        if await self.page.query_selector(sel):
            await self._os_click(sel)

    # the final button per variant: the single-page form has #signup-
    # button ("Sign Up"); the multi-step flow ends on a step button whose
    # text says what it adds (observed 2026-12-08: "Add password"). The
    # variant served changes per request, so the submit looks for both.
    _FINAL_BUTTONS = (
        ("#signup-button", r"sign\s*up"),
        ('button[type="submit"]', r"sign\s*up|add\s+password|create"),
        ("button", r"sign\s*up|add\s+password|create\s+account"),
    )

    def _record_post(self, response):
        if response.request.method == "POST":
            self.post_traffic.append(response)

    async def submit(self, polls: int = 40, *, dry_run: bool = False) -> bool:
        """Click the form's final button with a real mouse click once it
        is enabled - whichever variant Roblox is serving.

        Roblox keeps the button disabled until the form is complete, and a
        page-side click() is not what a person does - so, as in the walk
        that works, the click is a real one at the button's screen
        position. The page-side click is only the fallback. With
        ``dry_run`` the button is found and reported but never clicked.
        """
        # remember the error-looking text already on screen: after the
        # click only NEW text counts (the idle form has023 have its own copy)
        self._error_baseline = await self._visible_error_text()
        if not self._post_listener:
            self.page.on("response", self._record_post)
            self._post_listener = True
        self.post_traffic.clear()
        target, text = None, ""
        for _ in range(polls):
            found = await self._clickable_with_text(self._FINAL_BUTTONS)
            if found:
                target, text = found
                break
            await asyncio.sleep(0.5)
        else:
            print("[driver] submit: no final button ever became enabled")
            return False
        label = (text or "").strip()[:40]
        if dry_run:
            print(f"[driver] submit (dry-run): would click {target!r} "
                  f"({label!r})")
            return True
        if await self._os_click(target, tries=1):
            how = "real click"
        else:
            how = await self.page.evaluate(
                """(sel) => { const b = document.querySelector(sel);
                             if (b) b.click();
                             return b ? 'page click' : null; }""", target)
        print(f"[driver] submit: {how} on {target} ({label!r})")
        return how is not None

    async def _clickable_with_text(self, selectors) -> tuple | None:
        """The first of ``selectors`` naming an enabled, on-screen control
        whose text matches the multi-variant patterns; ``(sel, text)``."""
        for sel, pattern in selectors:
            found = await self.page.evaluate(
                """([sel, pattern]) => {
                    const re = new RegExp(pattern, 'i');
                    const onScreen = (e) => {
                        if (e.disabled) return false;
                        const r = e.getBoundingClientRect();
                        if (r.width <= 0 || r.height <= 0) return false;
                        const cx = r.x + r.width / 2, cy = r.y + r.height / 2;
                        if (cx < 0 || cy < 0 || cx > window.innerWidth || cy > window.innerHeight) return false;
                        const s = getComputedStyle(e);
                        return s.display !== 'none' && s.visibility !== 'hidden' && s.opacity !== '0';
                    };
                    for (const e of document.querySelectorAll(sel)) {
                        if (onScreen(e) && re.test(e.textContent || '')) {
                            return (e.textContent || '').trim().slice(0, 60);
                        }
                    }
                    return null;
                }""",
                [sel, pattern],
            )
            if found is not None and found is not False:
                return sel, found
        return None

    async def wait_outcome(self, timeout_s: float = 45.0) -> dict:
        """Wait for the site to react to Sign Up and classify the reaction.

        The click itself proves nothing: the reaction (press-and-hold
        modal, navigation past the form, inline errors) takes seconds to
        render. Polls until one appears and returns

            {"outcome": "challenge" | "submitted" | "error" | "unknown",
             "url": str, "errors": [str, ...]}

        "unknown" means nothing changed before the timeout - callers must
        treat it as a failure, never as success.

        Only a move from the form to the site counts as submitted (checked
        first: Roblox navigates away only after accepting the signup). A
        page that never loaded the form, or left the site, proves nothing.
        """
        deadline = time.monotonic() + timeout_s
        while True:
            url = self.page.url
            if self._left_form_for_the_site(url):
                return {"outcome": "submitted", "url": url, "errors": []}
            if await self.challenge_present():
                return {"outcome": "challenge", "url": url, "errors": []}
            errors = await self.form_errors()
            if errors:
                return {"outcome": "error", "url": url, "errors": errors}
            if time.monotonic() >= deadline:
                network = []
                for response in self.post_traffic:
                    try:
                        body = (await response.text())[:200]
                    except Exception:
                        body = "(unreadable)"
                    network.append({"status": response.status,
                                    "url": response.url[:120], "body": body})
                return {"outcome": "unknown", "url": url, "errors": [],
                        "network": network}
            await asyncio.sleep(0.5)

    def _left_form_for_the_site(self, url: str) -> bool:
        return "roblox.com" in url and self.FORM_PATH not in url

    async def challenge_present(self) -> bool:
        return await self.page.evaluate(
            "() => /verify you're human|press and hold/i"
            ".test(document.documentElement.innerText)"
        )

    async def wait_challenge_cleared(self, timeout_s: float = 300.0) -> bool:
        """Wait for the human to complete the press-and-hold."""
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            if not await self.challenge_present():
                return True
            await asyncio.sleep(2)
        return False

    async def _visible_error_text(self) -> list:
        return await self.page.evaluate(
            """() => Array.from(document.querySelectorAll('span,div'))
                .filter(e => e.childElementCount === 0 && e.offsetParent !== null)
                .map(e => (e.textContent||'').trim())
                .filter(t => t && /error|invalid|already|taken/i.test(t)).slice(0, 20)"""
        )

    async def form_errors(self) -> list:
        """Error-looking texts on screen that appeared since submit().

        Before submit() the baseline is unknown, so everything visible is
        returned (as before); after it only NEW text counts, so static
        page copy can never be mistaken for a signup error.
        """
        texts = await self._visible_error_text()
        baseline = self._error_baseline
        if baseline is None:
            return texts
        return [t for t in texts if t not in baseline]
