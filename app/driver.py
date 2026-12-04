"""OS-level signup form driver: ported from the proven manual-verify walk.

Drives Roblox's signup form with the techniques that survived live
testing: viewport-filtered field targeting, clipboard paste (per-key
input is mangled on some systems), Enter-key step advancement, and
enabled-button detection. The press-and-hold challenge is NEVER
automated - the human performs it; the driver only waits for it to clear.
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


class OSFormDriver:
    """pyautogui/pyperclip are imported lazily inside methods so this
    module can be imported on headless machines (CI) without a display."""
    """Fills Roblox's signup form via real OS input; human does the hold."""

    SIGNUP_URL = "https://www.roblox.com/createaccount"

    def __init__(self, page):
        self.page = page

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

    async def form_errors(self) -> list:
        return await self.page.evaluate(
            """() => Array.from(document.querySelectorAll('span,div'))
                .filter(e => e.childElementCount === 0 && e.offsetParent !== null)
                .map(e => (e.textContent||'').trim())
                .filter(t => /error|invalid|already|taken/i.test(t)).slice(0, 4)"""
        )
