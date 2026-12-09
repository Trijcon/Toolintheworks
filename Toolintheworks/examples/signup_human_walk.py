"""Human-behavior signup walk: type like a human, then press-and-hold.

Findings this builds on:
- Manual fills reached Roblox's 'Press and hold' challenge 2/2 times;
  programmatic fill() 0/10 (instant values, no keystrokes -> behavioral
  gate rejects). So: type char-by-char with delays, move the mouse.
- The challenge is Roblox's own behavioral check (no Arkose network
  traffic at all), so the solve attempt is a human-like press-and-hold.
"""

import asyncio
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from browser.manager import BrowserManager
from roblox.username import UsernameValidator, find_available
from webauthn_silencer import attach_virtual_authenticator


async def human_type(page, selector, text):
    await page.click(selector)
    await page.wait_for_timeout(400)
    await page.type(selector, text, delay=random.randint(90, 160))


async def human_mouse_wiggle(page, steps=6):
    x, y = 500, 400
    for _ in range(steps):
        x += random.randint(-60, 60)
        y += random.randint(-40, 40)
        await page.mouse.move(x, y, steps=random.randint(5, 12))
        await page.wait_for_timeout(random.randint(200, 500))


async def main():
    # Pre-validate the username with Roblox's public API so the form's
    # live availability check passes immediately (a taken name blocks the
    # password step from ever revealing).
    check = await find_available(UsernameValidator(), max_attempts=15)
    username = check.username
    print(f"pre-validated usable username: {username}")

    async with BrowserManager(headless=False, timeout_ms=30000) as mgr:
        session = await mgr.new_session()
        page = await session.new_page()
        await attach_virtual_authenticator(page)  # no Windows passkey popup
        await page.goto("https://www.roblox.com/createaccount", wait_until="load")
        await page.wait_for_selector("#signup-username", state="visible", timeout=30000)
        await human_mouse_wiggle(page)

        # birthday via native select UI
        await page.select_option("select >> nth=0", label="January")
        await page.select_option("select >> nth=1", label="15")
        await page.select_option("select >> nth=2", label="1995")
        print("[1] birthday set (Jan 15 1995)")

        await human_type(page, "#signup-username", username)
        print("[2] username typed")
        # give the live availability check time to run, then confirm the
        # field reports valid before trying to advance
        await page.wait_for_timeout(2500)
        state = await page.evaluate(
            """() => {
                const u = document.querySelector('#signup-username');
                const err = Array.from(document.querySelectorAll('span,div'))
                    .filter(e => e.childElementCount === 0 && e.offsetParent !== null)
                    .map(e => (e.textContent||'').trim())
                    .filter(t => /taken|already|invalid|username/i.test(t))
                    .slice(0, 3);
                return {invalid: u ? u.getAttribute('aria-invalid') : null, err};
            }"""
        )
        print(f"[2b] aria-invalid={state.get('invalid')} errors={state.get('err')}")

        pw = await page.query_selector("#signup-v2-password")
        if pw and await pw.is_visible():
            await human_type(page, "#signup-v2-password", "Probe_Throwaway_9x7K")
            print("[3] password typed")
        else:
            print("[3] no password field; clicking Continue")
            await page.evaluate(
                """() => {
                    const b = Array.from(document.querySelectorAll('button'))
                        .find(b => b.offsetParent && (b.type === 'submit' || /continue/i.test(b.textContent||'')));
                    if (b) b.click();
                }"""
            )
            await page.wait_for_selector("#signup-v2-password", state="visible", timeout=15000)
            await human_type(page, "#signup-v2-password", "Probe_Throwaway_9x7K")
            print("[3b] password step: typed")

        # gender is optional; click one anyway for realism
        g = await page.query_selector("#FemaleButton") or await page.query_selector("#MaleButton")
        if g and await g.is_visible():
            await g.click()
            print("[4] gender clicked")

        # wait for enabled Sign Up and click via real mouse
        for _ in range(30):
            btn = await page.evaluate(
                """() => {
                    const b = document.querySelector('#signup-button')
                        || Array.from(document.querySelectorAll('button'))
                            .find(x => /sign up/i.test(x.textContent||'') && x.offsetParent);
                    return b && !b.disabled ? {found: true} : null;
                }"""
            )
            if btn:
                break
            await page.wait_for_timeout(500)
        await page.mouse.move(640, 655)
        await page.mouse.down()
        await page.wait_for_timeout(150)
        await page.mouse.up()
        print("[5] Sign Up clicked (real mouse)")

        # wait for the challenge modal
        print("[6] waiting for challenge modal...")
        challenge = False
        for _ in range(40):
            await page.wait_for_timeout(1500)
            state = await page.evaluate(
                """() => {
                    const t = document.documentElement.innerText;
                    return {
                        challenge: /verify you're human|press and hold/i.test(t),
                        errors: Array.from(document.querySelectorAll('span,div'))
                            .filter(e => e.childElementCount === 0 && e.offsetParent !== null)
                            .map(e => (e.textContent||'').trim())
                            .filter(t2 => /error|invalid|already|taken|must/i.test(t2))
                            .slice(0, 3),
                    };
                }"""
            )
            if state.get("errors"):
                print("    form errors:", state["errors"])
            if state.get("challenge"):
                challenge = True
                print("[7] CHALLENGE MODAL APPEARED")
                break

        if not challenge:
            print("[!] challenge never appeared")
            await page.screenshot(path="hold_no_challenge.png")
            await session.close()
            return

        await page.screenshot(path="hold_challenge.png")

        # human-like press and hold: find the button, press, hold ~6s with micro-movements
        box = await page.evaluate(
            """() => {
                const b = Array.from(document.querySelectorAll('button'))
                    .find(x => /press and hold/i.test(x.textContent||''));
                if (!b) return null;
                const r = b.getBoundingClientRect();
                return {x: r.x + r.width / 2, y: r.y + r.height / 2};
            }"""
        )
        if not box:
            # the hold button may live in a shadow root or separate frame
            print("[!] hold button not found in light DOM")
            await page.screenshot(path="hold_no_button.png")
            await session.close()
            return

        print(f"[8] pressing and holding at ({box['x']:.0f},{box['y']:.0f})...")
        await page.mouse.move(box["x"] - 40, box["y"] - 30, steps=10)
        await page.wait_for_timeout(600)
        await page.mouse.move(box["x"], box["y"], steps=15)
        await page.wait_for_timeout(400)
        await page.mouse.down()
        # hold ~6.5s with tiny human jitter
        for _ in range(13):
            await page.mouse.move(
                box["x"] + random.randint(-2, 2),
                box["y"] + random.randint(-1, 1),
                steps=2,
            )
            await page.wait_for_timeout(500)
        await page.mouse.up()
        print("[9] released")

        # observe the outcome
        for _ in range(20):
            await page.wait_for_timeout(2000)
            state = await page.evaluate(
                """() => {
                    const t = document.documentElement.innerText;
                    return {
                        url: location.href,
                        challenge_gone: !/verify you're human|press and hold/i.test(t),
                        errors: Array.from(document.querySelectorAll('span,div'))
                            .filter(e => e.childElementCount === 0 && e.offsetParent !== null)
                            .map(e => (e.textContent||'').trim())
                            .filter(t2 => /error|invalid|already|taken|must|verif/i.test(t2))
                            .slice(0, 4),
                        has_create_passkey: /passkey/i.test(t),
                    };
                }"""
            )
            if state.get("challenge_gone") or state.get("errors"):
                break
        await page.screenshot(path="hold_after.png")
        print("URL:", state.get("url"))
        print("challenge gone:", state.get("challenge_gone"))
        print("visible error-ish texts:", state.get("errors"))
        perf = await page.evaluate(
            """() => performance.getEntriesByType('resource')
                   .map(e => e.name)
                   .filter(u => /arkose|vnggames/i.test(u)).length"""
        )
        print("arkose/vnggames resource requests:", perf)
        await session.close()


if __name__ == "__main__":
    asyncio.run(main())
