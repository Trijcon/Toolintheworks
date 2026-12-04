"""Manual-verify signup: automation fills everything, YOU do the hold.

The script fills the signup form (pre-validated username, clipboard
paste), clicks Sign Up, and waits at the challenge modal. From that
moment, PRESS AND HOLD the button yourself. The script watches for the
outcome and reports it.

Do not touch anything until the modal appears - then it's your turn.
"""

import asyncio
import os
import random
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import pyautogui

pyautogui.FAILSAFE = True

from browser.manager import BrowserManager
from dotenv import load_dotenv
from fleet.proxies import _parse_proxy as parse_proxy_url
from fleet.proxies import as_playwright
from roblox.username import UsernameValidator, find_available
from webauthn_silencer import attach_virtual_authenticator

SIGNUP_URL = "https://www.roblox.com/createaccount"


async def main():
    load_dotenv()
    # FRESH IP: tonight's automated attempts burned this session's PX
    # reputation (even manual holds now fail). The proxy login embeds a
    # session id - regenerating it gives a different residential exit.
    proxy_url = os.environ.get("PROXY_URL", "").strip()
    proxy_entry = None
    if proxy_url:
        fresh_suffix = "".join(random.choices("abcdefghijklmnopqrstuvwxyzABCDEF0123456789", k=10))
        fresh_url = re.sub(r"session-[A-Za-z0-9]+", f"session-{fresh_suffix}", proxy_url)
        proxy_entry = parse_proxy_url(fresh_url)
        print(f"[fresh-ip] using proxy session {fresh_suffix}")
    check = await find_available(UsernameValidator(), max_attempts=15)
    username = check.username
    print("=" * 64)
    print(f"Username for the form: {username}")
    print("Hands off until the 'Verify you're human' modal appears -")
    print("THEN it's your turn: press and hold the button until it clears.")
    print("=" * 64)

    async with BrowserManager(headless=False, timeout_ms=30000) as mgr:
        session = await mgr.new_session(
            **({"proxy": as_playwright(proxy_entry)} if proxy_entry else {})
        )
        page = await session.new_page()
        await attach_virtual_authenticator(page)
        for attempt in range(3):
            try:
                await page.goto(SIGNUP_URL, wait_until="load")
                break
            except Exception as exc:
                print(f"navigation attempt {attempt + 1} failed: {exc}")
                await page.wait_for_timeout(3000)
        else:
            print("STOPPING: navigation kept failing")
            await session.close()
            return
        await page.wait_for_selector("#signup-username", state="visible", timeout=30000)

        await page.select_option("select >> nth=0", label="January")
        await page.select_option("select >> nth=1", label="15")
        await page.select_option("select >> nth=2", label="1995")
        print("[0] birthday set")

        # clipboard paste for exact text (verified, retried)
        import pyperclip

        async def paste_into(sel: str, text: str, tries: int = 3) -> bool:
            for attempt in range(1, tries + 1):
                pos = await page.evaluate(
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
                                y: window.screenY + chromeTop + r.y + r.height / 2,
                                inViewport: inViewport.length > 0};
                    }""",
                    sel,
                )
                if not pos or not pos.get("inViewport"):
                    await page.wait_for_timeout(1500)
                    continue
                pyautogui.moveTo(int(pos["x"]), int(pos["y"]), duration=0.4)
                pyautogui.click()
                time.sleep(0.3)
                pyperclip.copy(text)
                pyautogui.hotkey("ctrl", "v")
                time.sleep(0.6)
                value = await page.evaluate(
                    f"() => (document.querySelector('{sel}') || {{value:''}}).value"
                )
                if value == text:
                    return True
                print(f"    paste attempt {attempt} failed (value={value!r})")
            return False

        if not await paste_into("#signup-username", username):
            print("STOPPING: username paste failed")
            await session.close()
            return
        print("[1] username pasted:", username)
        await page.wait_for_timeout(2500)

        # multi-step variant: password stays hidden until this step advances
        pw_visible = await page.evaluate(
            """() => {
                const els = Array.from(document.querySelectorAll('input[type=password]'));
                return els.some(e => {
                    const r = e.getBoundingClientRect();
                    if (r.width <= 0 || r.height <= 0) return false;
                    const cx = r.x + r.width / 2, cy = r.y + r.height / 2;
                    return cx > 0 && cy > 0 && cx < window.innerWidth && cy < window.innerHeight;
                });
            }"""
        )
        if not pw_visible:
            print("[1b] password hidden — advancing with Enter...")
            pyautogui.press("enter")
            try:
                await page.wait_for_selector(
                    "input[type=password]", state="visible", timeout=15000
                )
                print("[1c] password step revealed")
            except Exception:
                print("STOPPING: password step never revealed")
                await page.screenshot(path="manual_no_password_step.png")
                await session.close()
                return

        if not await paste_into("input[type=password]", "Probe_Throwaway_9x7K"):
            print("STOPPING: password paste failed")
            await session.close()
            return
        print("[2] password pasted")

        g = await page.query_selector("#FemaleButton") or await page.query_selector("#MaleButton")
        if g and await g.is_visible():
            await g.click()
            print("[3] gender clicked")

        # wait for Sign Up to become ENABLED (form must be fully valid)
        enabled = False
        for _ in range(30):
            state = await page.evaluate(
                """() => {
                    const b = document.querySelector('#signup-button')
                        || Array.from(document.querySelectorAll('button'))
                            .find(x => /sign up/i.test(x.textContent||'') && x.offsetParent);
                    if (!b) return null;
                    return {disabled: b.disabled};
                }"""
            )
            if state and state.get("disabled") is False:
                enabled = True
                break
            await page.wait_for_timeout(500)
        print(f"[4] Sign Up enabled: {enabled}")

        if enabled:
            pos = await page.evaluate("""() => {
                const b = document.querySelector('#signup-button')
                    || Array.from(document.querySelectorAll('button'))
                        .find(x => /sign up/i.test(x.textContent||'') && x.offsetParent);
                const r = b.getBoundingClientRect();
                const offX = (window.outerWidth - window.innerWidth) / 2;
                const chromeTop = window.outerHeight - window.innerHeight - offX;
                return {x: window.screenX + offX + r.x + r.width / 2,
                        y: window.screenY + chromeTop + r.y + r.height / 2};
            }""")
            pyautogui.moveTo(int(pos["x"]), int(pos["y"]), duration=0.4)
            pyautogui.click()
            print("[5] Sign Up clicked (OS-level)")
        else:
            print("[5] Sign Up stayed disabled — cannot proceed")
            await page.screenshot(path="manual_disabled.png")
            await session.close()
            return

        print("[6] watching for the challenge modal...")

        challenge = False
        for _ in range(40):
            await page.wait_for_timeout(1500)
            state = await page.evaluate(
                """() => ({
                    challenge: /verify you're human|press and hold/i.test(document.documentElement.innerText),
                    gone: !/create account/i.test(location.href + document.title) || location.pathname !== '/createaccount',
                    url: location.href,
                })"""
            )
            if state.get("challenge"):
                challenge = True
                break
            if state.get("gone"):
                print("[!] form left without challenge - url:", state.get("url"))
                break

        if not challenge:
            await page.screenshot(path="manual_no_challenge.png")
            print("No challenge appeared. Screenshot: manual_no_challenge.png")
            await session.close()
            return

        print()
        print("=" * 64)
        print("YOUR TURN! Press and hold the button until it clears.")
        print("The script watches for up to 5 minutes.")
        print("=" * 64)

        outcome_done = False
        for _ in range(150):  # 5 minutes at 2s
            await page.wait_for_timeout(2000)
            state = await page.evaluate(
                """() => ({
                    gone: !/verify you're human|press and hold|try again/i.test(document.documentElement.innerText),
                    errors: Array.from(document.querySelectorAll('span,div'))
                        .filter(e => e.childElementCount === 0 && e.offsetParent !== null)
                        .map(e => (e.textContent||'').trim())
                        .filter(t => /error|invalid|already|taken/i.test(t)).slice(0, 4),
                    url: location.href,
                })"""
            )
            if state.get("gone") or "/createaccount" not in state.get("url", ""):
                outcome_done = True
                break

        await page.screenshot(path="manual_after.png")
        print("=" * 64)
        print("OUTCOME:")
        print("  challenge cleared:", state.get("gone"))
        print("  errors:", state.get("errors"))
        print("  URL:", state.get("url"))
        print("  screenshot: manual_after.png")
        print("=" * 64)
        await session.close()


if __name__ == "__main__":
    asyncio.run(main())
