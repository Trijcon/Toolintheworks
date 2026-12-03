"""Capture Roblox's Arkose challenge parameters — v3 (performance-log capture).

Roblox's signup captcha needs a per-page-load data[blob]. v2 learned:
- the challenge runs in a blob: WORKER (no arkoselabs iframe exists)
- the real Arkose subdomain is arkoselabs.robloxapp.vnggames.com
- naive 'blob' substring matching hits CSP reports (false positives)

v3 therefore reads the browser's performance resource log (every request
is listed there with its full URL, retroactively), plus scans page HTML
for embedded blob values.

Run it, fill the signup form with throwaway data, stop at the puzzle.
"""

import argparse
import asyncio
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from browser.manager import BrowserManager
from webauthn_silencer import attach_virtual_authenticator

SIGNUP_URL = "https://www.roblox.com/createaccount"

BLOB_IN_HTML = re.compile(
    r'(?:data%5Bblob%5D=|"blob"\s*:\s*"|blob\'?\]\s*=\s*\')([A-Za-z0-9+/=_\-\.]{40,})'
)


async def run(minutes: float) -> None:
    print("=" * 64)
    print("Fill the signup form with THROWAWAY data, click Sign Up, and")
    print("STOP at the 'Verify you're human' puzzle. Capture is automatic.")
    print("=" * 64)

    async with BrowserManager(headless=False, timeout_ms=30000) as mgr:
        session = await mgr.new_session()
        page = await session.new_page()
        await attach_virtual_authenticator(page)  # no Windows passkey popup
        interesting_urls: list[str] = []
        blob: str | None = None

        async def poll():
            """Poll performance entries + page HTML until a blob shows up."""
            nonlocal blob
            while waited < deadline and blob is None:
                try:
                    entries = await page.evaluate(
                        """() => performance.getEntriesByType('resource')
                               .map(e => e.name)
                               .filter(u => /arkose|vnggames/i.test(u))"""
                    )
                    for url in entries:
                        if url not in interesting_urls:
                            interesting_urls.append(url)
                            print(f"  resource: {url[:200]}")
                        if "blob=" in url and blob is None:
                            blob = url.split("blob=")[1].split("&")[0]
                            print(f"*** BLOB FROM PERFORMANCE LOG ({len(blob)} chars) ***")

                    html = await page.evaluate("() => document.documentElement.innerHTML")
                    if blob is None:
                        m = BLOB_IN_HTML.search(html)
                        if m:
                            blob = m.group(1)
                            print(f"*** BLOB FROM PAGE HTML ({len(blob)} chars) ***")
                except Exception:
                    pass  # page busy mid-challenge; retry next tick
                await page.wait_for_timeout(2000)

        waited = 0.0
        deadline = minutes * 60
        poll_task = asyncio.create_task(poll())
        await page.goto(SIGNUP_URL, wait_until="load")

        while waited < deadline and blob is None:
            await page.wait_for_timeout(3000)
            waited += 3.0

        poll_task.cancel()
        Path("captured_urls.tmp").write_text("\n".join(interesting_urls), encoding="utf-8")
        if blob:
            Path("captured_blob.tmp").write_text(blob, encoding="utf-8")
            print(f"\nBLOB CAPTURED ({len(blob)} chars) -> captured_blob.tmp")
        else:
            print(f"\nNo blob in {minutes:.0f} minutes; "
                  f"{len(interesting_urls)} interesting URLs -> captured_urls.tmp")
        await session.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--minutes", type=float, default=5.0)
    asyncio.run(run(parser.parse_args().minutes))
