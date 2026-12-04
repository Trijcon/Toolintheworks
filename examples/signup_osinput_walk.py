"""OS-level input signup walk — the SendInput experiment.

Established findings (patchright experiment, 65d34b5): Roblox distinguishes
CDP-injected input (Playwright type/click) from OS-level input; browser
fingerprint patches don't help. This script therefore drives the REAL
mouse and keyboard via pyautogui (Windows SendInput) against a foreground
browser window, while Playwright is used ONLY for navigation, element
coordinates, and reading state.

WHAT HAPPENS: your physical cursor moves and types by itself for ~2-3
minutes. DO NOT touch the mouse or keyboard. Emergency stop: slam the
cursor into the top-left corner of the screen (pyautogui failsafe).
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

pyautogui.FAILSAFE = True  # slam cursor to top-left = abort

from browser.manager import BrowserManager
from roblox.username import UsernameValidator, find_available
from webauthn_silencer import attach_virtual_authenticator

SIGNUP_URL = "https://www.roblox.com/createaccount"

# Screen coordinates for a page element: the page itself knows its window's
# position (screenX/screenY) and chrome size, so we translate the element's
# bounding rect into screen space without any window-manager guesswork.
COORD_JS = """(sel) => {
    const el = document.querySelector(sel);
    if (!el) return null;
    const r = el.getBoundingClientRect();
    const offX = (window.outerWidth - window.innerWidth) / 2;
    const chromeTop = window.outerHeight - window.innerHeight - offX;
    return {
        x: window.screenX + offX + r.x + r.width / 2,
        y: window.screenY + chromeTop + r.y + r.height / 2,
        visible: r.width > 0 && r.height > 0,
    };
}"""


def pause(lo: float = 0.3, hi: float = 0.8) -> None:
    time.sleep(random.uniform(lo, hi))


def os_move_to(x: float, y: float) -> None:
    pyautogui.moveTo(int(x), int(y), duration=random.uniform(0.35, 0.7), tween=pyautogui.easeOutQuad)
    pause(0.15, 0.4)


def os_click(x: float, y: float) -> None:
    os_move_to(x, y)
    pyautogui.click()
    pause()


def os_type(text: str, interval_lo: float = 0.08, interval_hi: float = 0.16) -> None:
    for ch in text:
        pyautogui.write(ch, interval=0)
        time.sleep(random.uniform(interval_lo, interval_hi))


def os_press_and_hold(x: float, y: float, seconds: float) -> None:
    os_move_to(x, y)
    time.sleep(0.4)
    pyautogui.mouseDown()
    held = 0.0
    while held < seconds:
        pyautogui.moveRel(random.randint(-2, 2), random.randint(-1, 1), duration=0.15)
        time.sleep(0.35)
        held += 0.5
    pyautogui.mouseUp()


def foreground_the_browser() -> None:
    for title_part in ("Roblox", "Chromium", "Chrome"):
        windows = pygetwindow.getWindowsWithTitle(title_part)
        if windows:
            win = windows[0]
            try:
                if win.isMaximized is False:
                    win.maximize()
            except Exception:
                pass
            win.activate()
            time.sleep(1.0)
            print(f"window activated: {win.title[:50]}")
            return
    print("(!) could not find the browser window by title; assuming foreground")


async def main():
    check = await find_available(UsernameValidator(), max_attempts=15)
    username = check.username
    print(f"pre-validated usable username: {username}")
    print("=" * 64)
    print("YOUR MOUSE AND KEYBOARD WILL BE DRIVEN AUTOMATICALLY.")
    print("DO NOT TOUCH ANYTHING until the script says it is done.")
    print("EMERGENCY STOP: slam the cursor into the TOP-LEFT corner.")
    print("=" * 64)
    time.sleep(3.0)

    async with BrowserManager(headless=False, timeout_ms=30000) as mgr:
        session = await mgr.new_session()
        page = await session.new_page()
        await attach_virtual_authenticator(page)
        await page.goto(SIGNUP_URL, wait_until="load")
        await page.wait_for_selector("#signup-username", state="visible", timeout=30000)
        foreground_the_browser()

        # helper: element -> screen coords (JS runs on the event loop fine)
        async def screen_coords(sel: str):
            return await page.evaluate(COORD_JS, sel)

        # 1. birthday via Playwright select_option (accepted by the form in
        #    every walk; the gate complained at the password STEP, not here)
        await page.select_option("select >> nth=0", label="January")
        await page.select_option("select >> nth=1", label="15")
        await page.select_option("select >> nth=2", label="1995")
        print("[1] birthday set")
        pause()

        # 2. username: OS-level click + typing
        pos = await screen_coords("#signup-username")
        assert pos and pos["visible"], "username field not on screen"
        os_click(pos["x"], pos["y"])
        os_type(username)
        print("[2] username typed (OS-level)")
        await page.wait_for_timeout(2500)

        # 3. advance if multi-step
        pw = await page.query_selector("#signup-v2-password")
        if not (pw and await pw.is_visible()):
            btn = await screen_coords('button[type="submit"]')
            if not (btn and btn["visible"]):
                btn = await page.evaluate(
                    """(sel) => {
                        const b = Array.from(document.querySelectorAll('button'))
                            .find(b => b.offsetParent && /continue/i.test(b.textContent||''));
                        if (!b) return null;
                        const r = b.getBoundingClientRect();
                        const offX = (window.outerWidth - window.innerWidth) / 2;
                        const chromeTop = window.outerHeight - window.innerHeight - offX;
                        return {x: window.screenX + offX + r.x + r.width/2,
                                y: window.screenY + chromeTop + r.y + r.height/2};
                    }""",
                    "",
                )
            if btn:
                os_click(btn["x"], btn["y"])
                print("[3] Continue clicked (OS-level)")
            try:
                await page.wait_for_selector("#signup-v2-password", state="visible", timeout=20000)
                print("[3a] PASSWORD STEP UNLOCKED — OS input passed the gate!")
            except Exception:
                print("[3a] password step still locked even with OS-level input")
                await page.screenshot(path="osinput_locked.png")
                await session.close()
                return

        pos = await screen_coords("#signup-v2-password")
        os_click(pos["x"], pos["y"])
        os_type("Probe_Throwaway_9x7K")
        print("[4] password typed (OS-level)")
        pause()

        # 5. gender (optional, for realism)
        gender = await screen_coords("#FemaleButton") or await screen_coords("#MaleButton")
        if gender and gender["visible"]:
            os_click(gender["x"], gender["y"])
            print("[5] gender clicked")

        # 6. wait for enabled Sign Up and click it at OS level
        for _ in range(30):
            btn = await page.evaluate(
                """() => {
                    const b = document.querySelector('#signup-button')
                        || Array.from(document.querySelectorAll('button'))
                            .find(x => /sign up/i.test(x.textContent||'') && x.offsetParent);
                    if (!b || b.disabled) return null;
                    const r = b.getBoundingClientRect();
                    const offX = (window.outerWidth - window.innerWidth) / 2;
                    const chromeTop = window.outerHeight - window.innerHeight - offX;
                    return {x: window.screenX + offX + r.x + r.width/2,
                            y: window.screenY + chromeTop + r.y + r.height/2};
                }"""
            )
            if btn:
                break
            await page.wait_for_timeout(500)
        os_click(btn["x"], btn["y"])
        print("[6] Sign Up clicked (OS-level)")

        # 7. challenge modal?
        challenge = False
        for _ in range(40):
            await page.wait_for_timeout(1500)
            state = await page.evaluate(
                """() => ({
                    challenge: /verify you're human|press and hold/i.test(document.documentElement.innerText),
                })"""
            )
            if state.get("challenge"):
                challenge = True
                print("[7] CHALLENGE MODAL APPEARED")
                break

        if challenge:
            hold = await page.evaluate(
                """() => {
                    const b = Array.from(document.querySelectorAll('button'))
                        .find(x => /press and hold/i.test(x.textContent||''));
                    if (!b) return null;
                    const r = b.getBoundingClientRect();
                    const offX = (window.outerWidth - window.innerWidth) / 2;
                    const chromeTop = window.outerHeight - window.innerHeight - offX;
                    return {x: window.screenX + offX + r.x + r.width/2,
                            y: window.screenY + chromeTop + r.y + r.height/2};
                }"""
            )
            if hold:
                print(f"[8] OS press-and-hold at ({hold['x']:.0f},{hold['y']:.0f})...")
                os_press_and_hold(hold["x"], hold["y"], 6.5)
                print("[9] released")
            else:
                print("[!] hold button not found")

        # 10. outcome
        for _ in range(20):
            await page.wait_for_timeout(2000)
            state = await page.evaluate(
                """() => ({
                    challenge_gone: !/verify you're human|press and hold/i.test(document.documentElement.innerText),
                    errors: Array.from(document.querySelectorAll('span,div'))
                        .filter(e => e.childElementCount === 0 && e.offsetParent !== null)
                        .map(e => (e.textContent||'').trim())
                        .filter(t => /error|invalid|already|taken|must|verif/i.test(t))
                        .slice(0, 4),
                    url: location.href,
                })"""
            )
            if state.get("challenge_gone") or state.get("errors"):
                break
        await page.screenshot(path="osinput_after.png")
        print("challenge gone:", state.get("challenge_gone"))
        print("errors:", state.get("errors"))
        print("URL:", state.get("url"))
        print("DONE — you can use the computer again.")
        await session.close()


if __name__ == "__main__":
    asyncio.run(main())
