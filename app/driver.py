"""OS-level signup form driver: ported from the proven manual-verify walk.

Drives Roblox's signup form with the techniques that survived live
testing: viewport-filtered field targeting, clipboard paste (per-key
input is mangled on some systems), Enter-key step advancement, and
enabled-button detection. After Sign Up it waits for the site's real
reaction (wait_outcome) instead of assuming the click succeeded.
"""

import asyncio
import random
import time


def _pa():
    """pyautogui imported lazily: headless machines have no display."""
    import pyautogui

    return pyautogui


def _pc():
    """pyperclip imported lazily for the same reason."""
    import pyperclip

    return pyperclip


def check_os_input() -> None:
    """Fail fast before a paid solve: OS input + clipboard must work here.

    The form is typed through the OS (pyautogui) and pasted through the
    clipboard (pyperclip), so a missing display or clipboard tool would
    otherwise only surface AFTER the captcha solve was paid for. Raises
    RuntimeError naming the cause.
    """
    try:
        _pa().size()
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
                return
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

    async def _os_paste(self, sel: str, text: str, tries: int = 3) -> bool:
        import pyperclip

        for _ in range(tries):
            if await self._os_click(sel, tries=1):
                time.sleep(0.2)
                pyperclip.copy(text)
                _pc().hotkey("ctrl", "v")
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
        goto = goto or self.page.goto
        for attempt in range(3):
            try:
                await goto(self.SIGNUP_URL, wait_until="load")
                await self.page.wait_for_selector(
                    "#signup-username", state="visible", timeout=30000
                )
                return
            except Exception as exc:
                print(f"[driver] navigation attempt {attempt + 1} failed: {exc}")
                await asyncio.sleep(3)
        raise RuntimeError("signup page did not load after 3 attempts")

    async def set_birthday(self, year: str = "1995", month: str = "January",
                           day: str = "15") -> None:
        await self.page.select_option("select >> nth=0", label=month)
        await self.page.select_option("select >> nth=1", label=day)
        await self.page.select_option("select >> nth=2", label=year)

    async def fill_username(self, username: str) -> bool:
        return await self._os_paste("#signup-username", username)

    async def fill_password(self, password: str) -> bool:
        # single-page variant first, then multi-step (Enter to advance)
        if await self._os_paste("input[type=password]", password, tries=2):
            return True
        await self.page.evaluate(
            "() => document.querySelector('#signup-username')?.focus()"
        )
        _pa().press("enter")
        await self.page.wait_for_selector(
            "input[type=password]", state="visible", timeout=15000
        )
        return await self._os_paste("input[type=password]", password)

    async def pick_gender(self) -> None:
        sel = "#FemaleButton" if await self.page.query_selector("#FemaleButton") \
            else "#MaleButton"
        if await self.page.query_selector(sel):
            await self._os_click(sel)

    async def submit(self) -> bool:
        # remember the error-looking text already on screen: after the
        # click only NEW text counts (the idle form has its own copy)
        self._error_baseline = await self._visible_error_text()
        clicked = await self.page.evaluate(
            """() => {
                const visible = Array.from(document.querySelectorAll('button'))
                    .filter(b => b.offsetParent !== null && !b.disabled);
                const b = visible.find(x => x.id === 'signup-button')
                       || visible.find(x => /sign up/i.test(x.textContent||''));
                if (b) { const t = (b.textContent||'').trim().slice(0,30); b.click(); return t; }
                return null;
            }"""
        )
        print(f"[driver] submit: {clicked}")
        return clicked is not None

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
                return {"outcome": "unknown", "url": url, "errors": []}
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
