"""Decisive PX test: Capzy solve -> cookie injection -> fresh session.

If the seeded clearance suppresses the signup challenge, full autonomy is
achieved. If the challenge still appears, we have the definitive answer
that Roblox's embedded challenge is form-scoped and cannot be cleared by
page-level PX clearance.
"""

import asyncio
import random
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from captcha.capzy_client import CapzyClient, resolve_api_key
from dotenv import load_dotenv
from fleet.proxies import _parse_proxy as parse_proxy_url, as_playwright
from browser.manager import BrowserManager


async def main():
    load_dotenv()
    from captcha.capzy_client import resolve_api_key as capzy_key
    key = capzy_key()
    proxy_url = __import__("os").environ.get("PROXY_URL", "").strip()
    if not key or not proxy_url:
        print("Need CAPZY_API_KEY + PROXY_URL")
        return

    # fresh sticky session = fresh residential exit IP
    fresh = re.sub(r"session-[A-Za-z0-9]+",
                   "session-" + "".join(random.choices("abcdefghijkmnpqrstuvwxyz23456789", k=10)),
                   proxy_url)
    entry = parse_proxy_url(fresh)
    pw_proxy = as_playwright(entry)
    print(f"[px] fresh proxy session, exit IP will differ from burned sessions")

    client = CapzyClient(api_key=key, poll_interval_s=5.0, solve_timeout_s=180.0)
    print("[px] solving PerimeterX via Capzy through the proxy...")
    solution = await client.solve_perimeterx(
        "https://www.roblox.com/createaccount", proxy=pw_proxy
    )
    print(f"[px] SOLVED: {len(solution.cookies)} cookies, "
          f"UA={solution.user_agent[:50]}")

    async with BrowserManager(headless=False, timeout_ms=30000) as mgr:
        session = await mgr.new_session(proxy=pw_proxy,
                                        user_agent=solution.user_agent)
        page = session.pages[0] if session.pages else await session.new_page()
        # seed clearance BEFORE navigation
        await session.context.add_cookies(solution.cookies)
        print("[px] cookies seeded; navigating...")
        await page.goto("https://www.roblox.com/createaccount", wait_until="load")
        await page.wait_for_selector("#signup-username", state="visible",
                                     timeout=30000)
        print("[0] signup form OPEN")

        challenge = False
        for _ in range(20):
            state = await page.evaluate(
                "() => /verify you're human|press and hold/i"
                ".test(document.documentElement.innerText)"
            )
            if state:
                challenge = True
                break
            await page.wait_for_timeout(1500)

        print(f"CHALLENGE APPEARED: {challenge}")
        await page.screenshot(path="px_test_after.png")
        print("URL:", page.url)
        await session.close()


if __name__ == "__main__":
    asyncio.run(main())
