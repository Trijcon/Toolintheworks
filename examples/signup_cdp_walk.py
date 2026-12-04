"""Signup walk that runs inside YOUR REAL Chrome via CDP attach.

Why: your main Chrome passes PerimeterX cleanly (no challenge popup at
all), while automation Chromium gets challenged and rejected. Attaching
to your real browser inherits your genuine fingerprint, cookies, TLS
stack and session history.

HOW TO USE:
1. FULLY QUIT Chrome (check the system tray - Chrome must not be running)
2. Relaunch it with the debug port (paste into Win+R or a terminal):
       "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe" --remote-debugging-port=9222
3. Run this script. It connects to that Chrome, opens a new tab, fills
   the signup form, and if a challenge still appears, YOU do the hold
   in your own browser.

Note: while the debug port is open, avoid unrelated browsing - the port
allows local process control of that Chrome instance.
"""

import asyncio
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import pyautogui

pyautogui.FAILSAFE = True

from playwright.async_api import async_playwright

from roblox.username import UsernameValidator, find_available

SIGNUP_URL = "https://www.roblox.com/createaccount"
CDP_URL = "http://127.0.0.1:9222"

VISIBLE_JS = """(sel) => {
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
}"""


async def main():
    check = await find_available(UsernameValidator(), max_attempts=15)
    username = check.username
    print("=" * 64)
    print(f"pre-validated username: {username}")
    print("Connecting to your Chrome on port 9222...")
    print("(if this fails for 60s: fully quit Chrome, then relaunch it with")
    print('  --remote-debugging-port=9222 and try again)')
    print("=" * 64)

    async with async_playwright() as p:
        browser = None
        for attempt in range(20):
            try:
                browser = await p.chromium.connect_over_cdp(CDP_URL)
                break
            except Exception:
                print(f"  not up yet ({attempt + 1}/20)")
                await asyncio.sleep(3)
        if browser is None:
            print("Could not connect to Chrome on port 9222.")
            return

        context = browser.contexts[0] if browser.contexts else await browser.new_context()
        page = await context.new_page()
        print("[+] attached to your Chrome")

        # navigation with retries
        for attempt in range(3):
            try:
                await page.goto(SIGNUP_URL, wait_until="load")
                break
            except Exception as exc:
                print(f"[nav] attempt {attempt + 1} failed: {exc}")
                await page.wait_for_timeout(3000)
        await page.wait_for_selector("#signup-username", state="visible", timeout=30000)
        print("[0] signup form open")

        async def coords(sel: str):
            return await page.evaluate(VISIBLE_JS, sel)

        async def paste_into(sel: str, text: str, label: str) -> bool:
            import pyperclip

            pos = await coords(sel)
            if not pos:
                print(f"[!] {label}: field not found")
                return False
            pyautogui.moveTo(int(pos["x"]), int(pos["y"]), duration=0.4)
            pyautogui.click()
            time.sleep(0.3)
            pyperclip.copy(text)
            pyautogui.hotkey("ctrl", "v")
            time.sleep(0.6)
            value = await page.evaluate(
                f"() => {{ const els = Array.from(document.querySelectorAll('{sel}'));"
                f" const el = els.find(e => e.getBoundingClientRect().width > 0);"
                f" return el ? el.value : null; }}"
            )
            ok = value == text
            print(f"[+] {label}: {value!r} {'OK' if ok else 'MISMATCH'}")
            return ok

        # NOTE: birthday via Playwright select_option (fires proper events)
        await page.select_option("select >> nth=0", label="January")
        await page.select_option("select >> nth=1", label="15")
        await page.select_option("select >> nth=2", label="1995")
        print("[1] birthday set")

        if not await paste_into("#signup-username", username, "username"):
            await browser.close()
            return

        pw_ok = await paste_into("input[type=password]", "Probe_Throwaway_9x7K", "password")
        if not pw_ok:
            # multi-step variant: press Enter with the username focused
            await page.evaluate("() => document.querySelector('#signup-username')?.focus()")
            pyautogui.press("enter")
            try:
                await page.wait_for_selector("input[type=password]", state="visible", timeout=15000)
                pw_ok = await paste_into("input[type=password]", "Probe_Throwaway_9x7K", "password")
            except Exception:
                pass
        if not pw_ok:
            print("[!] password did not land; stopping")
            await browser.close()
            return

        g = await page.query_selector("#FemaleButton") or await page.query_selector("#MaleButton")
        if g:
            try:
                await g.click()
                print("[2] gender clicked")
            except Exception:
                pass

        await page.screenshot(path="cdp_filled.png")
        print("[3] form filled (screenshot: cdp_filled.png)")

        clicked = await page.evaluate(
            """() => {
                const visible = Array.from(document.querySelectorAll('button'))
                    .filter(b => b.offsetParent !== null && !b.disabled);
                const b = visible.find(x => x.id === 'signup-button')
                       || visible.find(x => /sign up/i.test(x.textContent||''));
                if (b) { const t = (b.textContent||'').trim().slice(0,30); b.click(); return t; }
                return null;
            }"""
        )
        print(f"[4] Sign Up clicked: {clicked}")

        challenge = False
        for _ in range(30):
            await page.wait_for_timeout(1500)
            state = await page.evaluate(
                "() => /verify you're human|press and hold/i.test(document.documentElement.innerText)"
            )
            if state:
                challenge = True
                break

        if challenge:
            print()
            print("=" * 64)
            print("CHALLENGE APPEARED - it's your turn: press and hold.")
            print("Watching for the outcome (up to 5 minutes)...")
            print("=" * 64)
        else:
            print("[5] no challenge modal appeared")

        for _ in range(150):
            await page.wait_for_timeout(2000)
            state = await page.evaluate(
                """() => ({
                    gone: !/verify you're human|press and hold/i.test(document.documentElement.innerText),
                    errors: Array.from(document.querySelectorAll('span,div'))
                        .filter(e => e.childElementCount === 0 && e.offsetParent !== null)
                        .map(e => (e.textContent||'').trim())
                        .filter(t => /error|invalid|already|taken/i.test(t)).slice(0, 4),
                    url: location.href,
                })"""
            )
            if state.get("gone") or "/createaccount" not in state.get("url", ""):
                break

        await page.screenshot(path="cdp_after.png")
        print("=" * 64)
        print("OUTCOME:")
        print("  challenge gone:", state.get("gone"))
        print("  errors:", state.get("errors"))
        print("  URL:", state.get("url"))
        print("=" * 64)
        # Disconnect (leave the user's Chrome running)
        await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
