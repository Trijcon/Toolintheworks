"""OS-input walk v2: every step is VERIFIED before proceeding.

After each OS-level action the script asks the page whether the action
actually landed (activeElement, field value) and screenshots the state,
so a failure pinpoints the exact broken step instead of ending in a
mystery.
"""

import asyncio
import random
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import pyautogui
import pygetwindow

pyautogui.FAILSAFE = True

from browser.manager import BrowserManager
from roblox.username import UsernameValidator, find_available
from webauthn_silencer import attach_virtual_authenticator

SIGNUP_URL = "https://www.roblox.com/createaccount"

shot_dir = Path("osinput_steps")

COORD_JS = """(sel) => {
    const isVisible = (e) => {
        const r = e.getBoundingClientRect();
        if (r.width <= 0 || r.height <= 0) return false;
        const s = getComputedStyle(e);
        return s.display !== 'none' && s.visibility !== 'hidden';
    };
    const els = Array.from(document.querySelectorAll(sel));
    const visible = els.filter(isVisible);
    const el = visible[0] || els[0];
    if (!el) return null;
    const r = el.getBoundingClientRect();
    const offX = (window.outerWidth - window.innerWidth) / 2;
    const chromeTop = window.outerHeight - window.innerHeight - offX;
    return {x: window.screenX + offX + r.x + r.width / 2,
            y: window.screenY + chromeTop + r.y + r.height / 2,
            visible: visible.length > 0,
            matches: els.length};
}"""


def pause(lo: float = 0.3, hi: float = 0.7) -> None:
    time.sleep(random.uniform(lo, hi))


def os_move_to(x: float, y: float) -> None:
    pyautogui.moveTo(int(x), int(y), duration=random.uniform(0.35, 0.7), tween=pyautogui.easeOutQuad)
    pause(0.15, 0.4)


def os_click(x: float, y: float) -> None:
    pyautogui.moveTo(int(x), int(y), duration=random.uniform(0.3, 0.6), tween=pyautogui.easeOutQuad)
    pause(0.1, 0.3)
    pyautogui.click()
    pause()


def os_type(text: str) -> None:
    """Paste via clipboard: immune to per-key layout/IME/macro mangling
    (this system rewrites synthetic 'x' keystrokes into 'w0w')."""
    import pyperclip

    pyperclip.copy(text)
    time.sleep(0.2)
    pyautogui.hotkey("ctrl", "v")
    time.sleep(0.3)


async def verified_click(page, sel: str, label: str, shot_dir: Path, step: int) -> bool:
    pos = await page.evaluate(COORD_JS, sel)
    if not pos:
        print(f"[{step}] {label}: element not found")
        return False
    os_click(pos["x"], pos["y"])
    focused = await page.evaluate(
        "() => document.activeElement ? (document.activeElement.id || document.activeElement.tagName) : 'none'"
    )
    ok = sel.lstrip("#") in (focused or "") or (focused or "").lower() == "button"
    print(f"[{step}] {label}: clicked at ({pos['x']:.0f},{pos['y']:.0f}) -> focus={focused!r} {'OK' if ok else 'MISMATCH'}")
    await page.screenshot(path=str(shot_dir / f"step{step}.png"))
    return True


async def verified_type(page, sel: str, text: str, label: str, step: int) -> tuple[bool, str]:
    """Type via OS keystrokes; return (matches_expected, actual_field_value).

    A mismatch with a non-empty value usually means the site auto-modified
    the text (e.g. Roblox's live username suggestion) - that value is fine.
    """
    pos = await page.evaluate(COORD_JS, sel)
    if not pos:
        print(f"[{step}] {label}: element not found")
        return False, ""
    os_click(pos["x"], pos["y"])
    focused = await page.evaluate(
        "() => document.activeElement ? (document.activeElement.id || document.activeElement.tagName) : 'none'"
    )
    if sel.lstrip("#") not in (focused or ""):
        # A click-blocking overlay may cover the field; focus the VISIBLE
        # node directly (first-match nodes can be hidden A/B templates).
        focus_result = await page.evaluate(
            """(sel) => {
                const els = Array.from(document.querySelectorAll(sel));
                const el = els.find(e => e.getBoundingClientRect().width > 0 && e.offsetParent !== null) || els[0];
                if (!el) return 'no-element';
                if (el.disabled) return 'disabled';
                if (el.readOnly) return 'readonly';
                el.focus();
                return document.activeElement === el ? 'focused' : 'focus-failed';
            }""",
            sel,
        )
        focused = await page.evaluate(
            "() => document.activeElement ? (document.activeElement.id || document.activeElement.tagName) : 'none'"
        )
        print(f"    (click focus missed; visible-node focus -> {focus_result!r}, active={focused!r})")
    os_type(text)
    await page.wait_for_timeout(400)
    value = await page.evaluate(f"() => (document.querySelector('{sel}') || {{value:''}}).value")
    ok = value == text
    print(f"[{step}] {label}: focus={focused!r} value={value!r} {'OK' if ok else 'SITE-MODIFIED/MISS'}")
    await page.screenshot(path=str(shot_dir / f"step{step}.png"))
    return ok, value


async def main():
    check = await find_available(UsernameValidator(), max_attempts=15)
    username = check.username
    print(f"pre-validated username: {username}")
    shot_dir.mkdir(exist_ok=True)

    async with BrowserManager(headless=False, timeout_ms=30000) as mgr:
        session = await mgr.new_session()
        page = await session.new_page()
        await attach_virtual_authenticator(page)
        await page.goto(SIGNUP_URL, wait_until="load")
        await page.wait_for_selector("#signup-username", state="visible", timeout=30000)

        for title_part in ("Roblox", "Chromium", "Chrome"):
            windows = pygetwindow.getWindowsWithTitle(title_part)
            if windows:
                windows[0].activate()
                time.sleep(1.0)
                break

        # birthday MUST be set before the username step will advance
        await page.select_option("select >> nth=0", label="January")
        await page.select_option("select >> nth=1", label="15")
        await page.select_option("select >> nth=2", label="1995")
        print("[0] birthday set (Jan 15 1995)")
        await page.wait_for_timeout(500)

        ok, typed_value = await verified_type(page, "#signup-username", username, "username", 1)
        if not typed_value:
            print("STOPPING: typing did not land — inspect osinput_steps/step1.png")
            await session.close()
            return
        if not ok:
            # Roblox's live auto-suggestion rewrote the name to an available
            # variant mid-typing; the rewritten value is what will be used.
            print(f"[1b] site auto-modified the username -> using {typed_value!r}")
        await page.wait_for_timeout(2500)

        pw = await page.evaluate(
            """() => {
                const els = Array.from(document.querySelectorAll('input[type=password]'));
                return els.some(e => {
                    const r = e.getBoundingClientRect();
                    if (r.width <= 0 || r.height <= 0) return false;
                    const s = getComputedStyle(e);
                    return s.display !== 'none' && s.visibility !== 'hidden';
                });
            }"""
        )
        if pw:
            print("single-page variant: password already visible")
        else:
            print("multi-step variant: pressing Enter (field already focused)")
            pyautogui.press("enter")
            try:
                await page.wait_for_selector("#signup-v2-password", state="visible", timeout=15000)
                print("[2] PASSWORD STEP UNLOCKED via Enter")
            except Exception:
                print("[2] Enter did not advance; retrying with fresh-coordinate click")
                pos = await page.evaluate(
                    """() => {
                        const b = Array.from(document.querySelectorAll('button'))
                            .find(b => b.offsetParent && /continue|sign up/i.test(b.textContent||''));
                        if (!b) return null;
                        const r = b.getBoundingClientRect();
                        const offX = (window.outerWidth - window.innerWidth) / 2;
                        const chromeTop = window.outerHeight - window.innerHeight - offX;
                        return {x: window.screenX + offX + r.x + r.width/2,
                                y: window.screenY + chromeTop + r.y + r.height/2};
                    }"""
                )
                if pos:
                    os_click(pos["x"], pos["y"])
                try:
                    await page.wait_for_selector("#signup-v2-password", state="visible", timeout=15000)
                    print("[2b] PASSWORD STEP UNLOCKED via click")
                except Exception:
                    print("STOPPING: password step never revealed — see osinput_steps/")
                    await session.close()
                    return
        ok2, _pw_value = await verified_type(
            page, "input[type=password]", "Probe_Throwaway_9x7K", "password", 3
        )
        if not ok2:
            print("STOPPING: password typing did not land")
            await session.close()
            return

        # submit
        pos = await page.evaluate(COORD_JS, "#signup-button")
        if not pos:
            pos = await page.evaluate(COORD_JS, 'button[type="submit"]')
        if pos:
            os_click(pos["x"], pos["y"])
            print("[submit] clicked")

        challenge = False
        for _ in range(40):
            await page.wait_for_timeout(1500)
            state = await page.evaluate(
                "() => /verify you're human|press and hold/i.test(document.documentElement.innerText)"
            )
            if state:
                challenge = True
                print("[challenge] modal appeared")
                break
        if challenge:
            # The hold button may live in a shadow root or a nested frame;
            # try Playwright locators first (shadow-piercing), then frames,
            # then a geometric fallback (the modal is reliably centered).
            import re as _re

            hold = None
            locator = page.get_by_role("button", name=_re.compile("press and hold", _re.I))
            try:
                box = await locator.bounding_box(timeout=3000)
            except Exception:
                box = None
            if box:
                hold = box
                print("[hold] found via page locator")
            if not hold:
                for frame in page.frames:
                    if frame == page.main_frame:
                        continue
                    try:
                        floc = frame.get_by_role("button", name=_re.compile("press and hold", _re.I))
                        fbox = await floc.bounding_box(timeout=2000)
                        if fbox:
                            hold = fbox
                            print(f"[hold] found in frame {frame.url[:60]}")
                            break
                    except Exception:
                        continue
            if not hold:
                hold = await page.evaluate(
                    """() => {
                        const offX = (window.outerWidth - window.innerWidth) / 2;
                        const chromeTop = window.outerHeight - window.innerHeight - offX;
                        return {x: offX + window.innerWidth / 2,
                                y: chromeTop + window.innerHeight * 0.6,
                                width: 200, height: 30};
                    }"""
                )
                print("[hold] geometric fallback (modal center)")
            if hold:
                off = await page.evaluate(
                    """() => {
                        const offX = (window.outerWidth - window.innerWidth) / 2;
                        const chromeTop = window.outerHeight - window.innerHeight - offX;
                        return {offX, chromeTop, screenX: window.screenX, screenY: window.screenY};
                    }"""
                )
                hx = off["screenX"] + off["offX"] + hold["x"] + hold["width"] / 2
                hy = off["screenY"] + off["chromeTop"] + hold["y"] + hold["height"] / 2
                print(f"[hold] OS press-and-hold at ({hx:.0f},{hy:.0f})...")
                # ONE clean press-and-hold: no pre-click (a short click
                # counts as a failed attempt), continuous micro-tremor
                # while held, randomized duration.
                for attempt in range(1, 4):
                    os_move_to(hx, hy)
                    time.sleep(random.uniform(0.5, 0.9))
                    pyautogui.mouseDown()
                    held = 0.0
                    target = random.uniform(5.0, 8.0)
                    while held < target:
                        pyautogui.moveRel(random.randint(-1, 1), random.randint(-1, 1), duration=0.08)
                        time.sleep(random.uniform(0.05, 0.12))
                        held += 0.15
                    pyautogui.mouseUp()
                    print(f"[hold] attempt {attempt}: held {target:.1f}s, released")
                    await page.wait_for_timeout(2500)
                    still = await page.evaluate(
                        "() => /verify you're human|press and hold|try again/i.test(document.documentElement.innerText)"
                    )
                    if not still:
                        print("[hold] CHALLENGE CLEARED on attempt", attempt)
                        break
                    print(f"[hold] attempt {attempt} not accepted; retrying...")
                print("[hold] released")
            else:
                print("[!] hold button not found on page or frames")

        for _ in range(20):
            await page.wait_for_timeout(2000)
            state = await page.evaluate(
                """() => ({
                    gone: !/verify you're human|press and hold/i.test(document.documentElement.innerText),
                    errors: Array.from(document.querySelectorAll('span,div'))
                        .filter(e => e.childElementCount === 0 && e.offsetParent !== null)
                        .map(e => (e.textContent||'').trim())
                        .filter(t => /error|invalid|already|taken|must/i.test(t)).slice(0, 4),
                    url: location.href,
                })"""
            )
            if state.get("gone") or state.get("errors"):
                break
        await page.screenshot(path=str(shot_dir / "final.png"))
        print("challenge gone:", state.get("gone"))
        print("errors:", state.get("errors"))
        print("URL:", state.get("url"))
        print("DONE")
        await session.close()


if __name__ == "__main__":
    asyncio.run(main())
