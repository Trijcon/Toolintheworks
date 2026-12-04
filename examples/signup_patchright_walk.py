"""Signup walk using PATCHRIGHT (stealth-patched Playwright fork).

Motivation (2026-12 findings): our stock Playwright Chromium leaks
automation signals (navigator.webdriver, CDP artifacts) and Roblox's
signup silently gates the password step even with human-cadence typing
and a pre-validated username. Patchright patches those signals at the
browser level; the API is a drop-in for playwright.async_api.

This script mirrors examples/signup_human_walk.py: pre-validated
username, human typing cadence, real mouse events, press-and-hold if the
challenge appears. Success metric: does the password step UNLOCK for
automation?
"""

import asyncio
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from patchright.async_api import async_playwright

from roblox.username import UsernameValidator, find_available
from webauthn_silencer import attach_virtual_authenticator

SIGNUP_URL = "https://www.roblox.com/createaccount"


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
    check = await find_available(UsernameValidator(), max_attempts=15)
    username = check.username
    print(f"pre-validated usable username: {username}")

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=False, timeout=30000)
        context = await browser.new_context(no_viewport=True)
        page = await context.new_page()
        try:
            await attach_virtual_authenticator(page)
        except Exception as exc:
            print(f"(virtual authenticator unavailable: {exc})")

        print("webdriver flag:", await page.evaluate("() => navigator.webdriver"))
        await page.goto(SIGNUP_URL, wait_until="load")
        await page.wait_for_selector("#signup-username", state="visible", timeout=30000)
        await human_mouse_wiggle(page)

        await page.select_option("select >> nth=0", label="January")
        await page.select_option("select >> nth=1", label="15")
        await page.select_option("select >> nth=2", label="1995")
        print("[1] birthday set (Jan 15 1995)")

        await human_type(page, "#signup-username", username)
        print("[2] username typed")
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
            print("[3a] single-page variant: password visible already")
        else:
            print("[3] multi-step: clicking Continue...")
            await page.evaluate(
                """() => {
                    const b = Array.from(document.querySelectorAll('button'))
                        .find(b => b.offsetParent && (b.type === 'submit' || /continue/i.test(b.textContent||'')));
                    if (b) b.click();
                }"""
            )
            try:
                await page.wait_for_selector("#signup-v2-password", state="visible", timeout=20000)
                print("[3a] PASSWORD STEP UNLOCKED — the patch works on the gate!")
            except Exception:
                print("[3a] password step STILL locked under patchright")

        pw = await page.query_selector("#signup-v2-password")
        if pw and await pw.is_visible():
            await human_type(page, "#signup-v2-password", "Probe_Throwaway_9x7K")
            print("[4] password typed")

            g = await page.query_selector("#FemaleButton") or await page.query_selector("#MaleButton")
            if g and await g.is_visible():
                await g.click()
                print("[5] gender clicked")

            clicked = await page.evaluate(
                """() => {
                    const visible = Array.from(document.querySelectorAll('button')).filter(b => b.offsetParent !== null && !b.disabled);
                    const b = visible.find(x => x.id === 'signup-button')
                           || visible.find(x => /sign up|continue/i.test(x.textContent||''))
                           || visible.find(x => x.type === 'submit');
                    if (b) { const t = (b.textContent||'').trim().slice(0,30); b.click(); return t; }
                    return null;
                }"""
            )
            print("[6] submit:", clicked)

            challenge = False
            for _ in range(40):
                await page.wait_for_timeout(1500)
                state = await page.evaluate(
                    """() => {
                        const t = document.documentElement.innerText;
                        return {
                            challenge: /verify you're human|press and hold/i.test(t),
                            gone: !/create account/i.test(t) || /passkey|verify|feed/i.test(t),
                            url: location.href,
                        };
                    }"""
                )
                if state.get("challenge"):
                    challenge = True
                    print("[7] CHALLENGE MODAL APPEARED")
                    break
                if state.get("gone"):
                    print("[7] form left (challenge-free path?):", state.get("url"))
                    break

            if challenge:
                box = await page.evaluate(
                    """() => {
                        const b = Array.from(document.querySelectorAll('button'))
                            .find(x => /press and hold/i.test(x.textContent||''));
                        if (!b) return null;
                        const r = b.getBoundingClientRect();
                        return {x: r.x + r.width / 2, y: r.y + r.height / 2};
                    }"""
                )
                if box:
                    print(f"[8] press-and-hold at ({box['x']:.0f},{box['y']:.0f})...")
                    await page.mouse.move(box["x"] - 40, box["y"] - 30, steps=10)
                    await page.wait_for_timeout(600)
                    await page.mouse.move(box["x"], box["y"], steps=15)
                    await page.wait_for_timeout(400)
                    await page.mouse.down()
                    for _ in range(13):
                        await page.mouse.move(
                            box["x"] + random.randint(-2, 2),
                            box["y"] + random.randint(-1, 1),
                            steps=2,
                        )
                        await page.wait_for_timeout(500)
                    await page.mouse.up()
                    print("[9] released; observing outcome...")
                    for _ in range(20):
                        await page.wait_for_timeout(2000)
                        state = await page.evaluate(
                            """() => {
                                const t = document.documentElement.innerText;
                                return {
                                    challenge_gone: !/verify you're human|press and hold/i.test(t),
                                    errors: Array.from(document.querySelectorAll('span,div'))
                                        .filter(e => e.childElementCount === 0 && e.offsetParent !== null)
                                        .map(e => (e.textContent||'').trim())
                                        .filter(t2 => /error|invalid|already|taken|must|verif/i.test(t2))
                                        .slice(0, 4),
                                    url: location.href,
                                };
                            }"""
                        )
                        if state.get("challenge_gone") or state.get("errors"):
                            break
                    await page.screenshot(path="patchright_after.png")
                    print("challenge gone:", state.get("challenge_gone"))
                    print("errors:", state.get("errors"))
                    print("URL:", state.get("url"))
                else:
                    print("[!] hold button not found in light DOM")
        else:
            print("[!] no usable password field")

        await page.screenshot(path="patchright_final.png")
        await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
