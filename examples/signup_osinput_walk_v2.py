"""OS-input walk v2: every step is VERIFIED before proceeding.

After each OS-level action the script asks the page whether the action
actually landed (activeElement, field value) and screenshots the state,
so a failure pinpoints the exact broken step instead of ending in a
mystery.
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
import pygetwindow

pyautogui.FAILSAFE = True

from browser.manager import BrowserManager
from captcha.capzy_client import CapzyClient
from captcha.capzy_client import resolve_api_key as resolve_capzy_key
from dotenv import load_dotenv
from fleet.proxies import _parse_proxy as parse_proxy_url
from fleet.proxies import as_playwright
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


async def human_mouse_wiggle(page, steps=6):
    x, y = 500, 400
    for _ in range(steps):
        x += random.randint(-60, 60)
        y += random.randint(-40, 40)
        page_x = max(10, min(1270, x))
        page_y = max(10, min(710, y))
        try:
            pos = await page.evaluate(
                """(p) => {
                    const offX = (window.outerWidth - window.innerWidth) / 2;
                    const chromeTop = window.outerHeight - window.innerHeight - offX;
                    return {x: window.screenX + offX + p.x, y: window.screenY + chromeTop + p.y};
                }""",
                {"x": page_x, "y": page_y},
            )
        except Exception:
            await page.wait_for_timeout(600)  # navigation destroyed the context; skip a step
            continue
        pyautogui.moveTo(int(pos["x"]), int(pos["y"]), duration=random.uniform(0.3, 0.6))
        time.sleep(random.uniform(0.3, 0.7))


def os_press_and_hold_bezier(x: float, y: float) -> None:
    """Human-like press-and-hold: cubic-Bézier approach with overshoot,
    then continuous ~10Hz micro-tremor while held (anti-entropy-detector)."""
    # approach: start from a random offset, overshoot slightly, settle
    start_x, start_y = x + random.uniform(-180, -120), y + random.uniform(-90, 90)
    over_x, over_y = x + random.uniform(4, 12), y + random.uniform(-4, 4)
    steps = 34
    for i in range(steps):
        t = i / (steps - 1)
        # cubic ease-out + slight overshoot arc
        ease = 1 - (1 - t) ** 3
        cx1, cy1 = start_x + (x - start_x) * 0.3 + random.uniform(-6, 6), start_y + (y - start_y) * 0.3 + random.uniform(-6, 6)
        cx2, cy2 = start_x + (x - start_x) * 0.7 + random.uniform(-4, 4), start_y + (y - start_y) * 0.7 + random.uniform(-4, 4)
        bx = (
            (1 - t) ** 3 * start_x + 3 * (1 - t) ** 2 * t * cx1 + 3 * (1 - t) * t**2 * cx2 + t**3 * over_x
        )
        by = (
            (1 - t) ** 3 * start_y + 3 * (1 - t) ** 2 * t * cy1 + 3 * (1 - t) * t**2 * cy2 + t**3 * over_y
        )
        pyautogui.moveTo(int(bx), int(by))
        time.sleep(random.uniform(0.012, 0.035))
    pyautogui.moveTo(int(x), int(y), duration=0.12)
    time.sleep(random.uniform(0.4, 0.9))
    pyautogui.mouseDown()
    # hold: smooth random-walk tremor at ~10-20Hz (drifting target, not fixed grid)
    held = 0.0
    target = random.uniform(4.5, 7.5)
    tx, ty = 0.0, 0.0
    while held < target:
        tx += random.uniform(-0.8, 0.8)
        ty += random.uniform(-0.6, 0.6)
        tx, ty = max(-3, min(3, tx)), max(-2, min(2, ty))
        pyautogui.moveRel(int(round(tx * 0.3)), int(round(ty * 0.3)), duration=random.uniform(0.04, 0.09))
        time.sleep(random.uniform(0.02, 0.06))
        held += random.uniform(0.06, 0.12)
    pyautogui.mouseUp()


def os_move_to(x: float, y: float) -> None:
    pyautogui.moveTo(int(x), int(y), duration=random.uniform(0.35, 0.7), tween=pyautogui.easeOutQuad)
    pause(0.15, 0.4)


def os_click(x: float, y: float) -> None:
    os_move_to(x, y)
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
    load_dotenv()  # must run BEFORE reading any env var
    # PX PRE-SOLVE MODE: with CAPZY_API_KEY + PROXY_URL set, the challenge
    # is solved server-side BEFORE navigation; the browser then runs
    # through that same residential proxy wearing the solver's UA, with
    # the clearance cookies seeded - the press-and-hold never appears.
    # With PROXY_URL only: fresh residential IP, but the hold is done
    # MANUALLY if the challenge appears (MANUAL_HOLD=1).
    proxy_url = os.environ.get("PROXY_URL", "").strip()
    capzy_key = resolve_capzy_key()
    manual_hold = os.environ.get("MANUAL_HOLD", "").strip() == "1"
    px_mode = bool(proxy_url and capzy_key and not manual_hold)
    proxy_entry = None
    if proxy_url:
        # fresh sticky-session id each run -> fresh residential exit IP
        fresh_suffix = "".join(random.choices("abcdefghijklmnopqrstuvwxyzABCDEF0123456789", k=10))
        fresh_url = re.sub(r"session-[A-Za-z0-9]+", f"session-{fresh_suffix}", proxy_url)
        proxy_entry = parse_proxy_url(fresh_url)
        print(f"[proxy] fresh session: {fresh_suffix}")
    if not px_mode and not manual_hold:
        print("[px] CAPZY_API_KEY/PROXY_URL not both set - manual hold fallback")

    check = await find_available(UsernameValidator(), max_attempts=15)
    username = check.username
    print(f"pre-validated username: {username}")

    solution = None
    if px_mode:
        # Solve LAST, right before browser launch: _px3 clearance rotates
        # every ~60s, so freshness matters.
        print("[px] solving PerimeterX via Capzy (through your proxy)...")
        client = CapzyClient(api_key=capzy_key)
        px = await client.solve_perimeterx(
            SIGNUP_URL, proxy=as_playwright(proxy_entry)
        )
        solution = {"cookies": px.cookies, "user_agent": px.user_agent}
        print(f"[px] solved: {len(px.cookies)} clearance cookies")
    shot_dir.mkdir(exist_ok=True)

    async with BrowserManager(headless=False, timeout_ms=30000) as mgr:
        session_kwargs = {}
        if proxy_entry:
            session_kwargs["proxy"] = as_playwright(proxy_entry)
        if px_mode and solution:
            session_kwargs["user_agent"] = solution["user_agent"]
        session = await mgr.new_session(**session_kwargs)
        page = await session.new_page()
        await attach_virtual_authenticator(page)
        if px_mode and solution:
            await session.context.add_cookies(solution["cookies"])
            print("[px] clearance cookies seeded into context")
        # SESSION-GRAPH WARM-UP: land on the homepage, dwell, move the
        # mouse - PX scores page order and dwell times, and a session that
        # jumps straight to signup looks synthetic.
        await page.goto("https://www.roblox.com/", wait_until="load")
        await page.wait_for_timeout(4000)
        await human_mouse_wiggle(page, steps=10)
        await page.wait_for_timeout(6000)
        await human_mouse_wiggle(page, steps=6)
        print("[warm-up] homepage dwell done")
        for attempt in range(3):
            try:
                await page.goto(SIGNUP_URL, wait_until="load")
                break
            except Exception as exc:
                print(f"[nav] attempt {attempt + 1} failed: {exc}")
                await page.wait_for_timeout(3000)
        else:
            print("[nav] kept failing")
            await session.close()
            return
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
            if manual_hold:
                print()
                print("=" * 64)
                print("YOUR TURN! Press and hold the button until it clears.")
                print("The script watches for up to 5 minutes.")
                print("=" * 64)
                final_state = None
                for _ in range(150):
                    await page.wait_for_timeout(2000)
                    final_state = await page.evaluate(
                        """() => ({
                            gone: !/verify you're human|press and hold|try again/i.test(document.documentElement.innerText),
                            errors: Array.from(document.querySelectorAll('span,div'))
                                .filter(e => e.childElementCount === 0 && e.offsetParent !== null)
                                .map(e => (e.textContent||'').trim())
                                .filter(t => /error|invalid|already|taken/i.test(t)).slice(0, 4),
                            url: location.href,
                        })"""
                    )
                    if final_state.get("gone") or "/createaccount" not in final_state.get("url", ""):
                        break
                await page.screenshot(path="manual_hold_after.png")
                print("=" * 64)
                print("OUTCOME:")
                print("  challenge cleared:", final_state.get("gone"))
                print("  errors:", final_state.get("errors"))
                print("  URL:", final_state.get("url"))
                print("=" * 64)
            elif hold:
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
                # ONE clean Bézier-approach press-and-hold: continuous
                # ~10-20Hz micro-tremor while held (anti-entropy-detector),
                # randomized duration, up to 3 attempts.
                for attempt in range(1, 4):
                    os_press_and_hold_bezier(hx, hy)
                    print(f"[hold] attempt {attempt}: released")
                    await page.wait_for_timeout(2500)
                    still = await page.evaluate(
                        "() => /verify you're human|press and hold|try again/i.test(document.documentElement.innerText)"
                    )
                    if not still:
                        print("[hold] CHALLENGE CLEARED on attempt", attempt)
                        break
                    print(f"[hold] attempt {attempt} not accepted; retrying...")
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
