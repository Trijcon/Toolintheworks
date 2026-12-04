"""Capture Roblox's Arkose captcha data[blob] with manual form interaction.

Roblox's signup captcha requires a per-page-load ``data[blob]`` parameter
(verified: 2Captcha returns ERROR_CAPTCHA_UNSOLVABLE without it). The blob
is only served when the challenge actually initializes, and automating the
signup form is flaky (multi-step variants, disabled-button gating), so the
reliable way to capture it is: open the signup page in a visible browser,
fill the form by hand, and stop when the captcha appears - this script
records the blob and the challenge iframe automatically the moment the
challenge loads.

Usage:
    python examples/capture_captcha_blob.py            # 5-minute window
    python examples/capture_captcha_blob.py --minutes 8

Writes:
    captured_blob.tmp    the raw blob (feed to solve_with_blob.py)
    captured_iframe.tmp  the challenge iframe src (public key + injection target)

Nothing is submitted - fill the form, stop at the puzzle, close or let the
window time out.
"""

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from browser.manager import BrowserManager

SIGNUP_URL = "https://www.roblox.com/createaccount"


async def run(minutes: float) -> None:
    print("=" * 64)
    print("A browser window will open on Roblox's signup page.")
    print("Fill the form with any THROWAWAY data (nothing gets submitted):")
    print("  - Birthday: any adult date")
    print("  - Username / password: anything valid-looking")
    print("Click Sign Up and STOP as soon as the captcha puzzle appears.")
    print("This script captures the challenge data automatically.")
    print("=" * 64)

    async with BrowserManager(headless=False, timeout_ms=30000) as mgr:
        session = await mgr.new_session()
        page = await session.new_page()
        arkose: list[str] = []
        blob_holder: dict[str, str] = {}

        def on_request(req):
            url = req.url
            if "arkoselabs" in url or "blob=" in url:
                arkose.append(url)
                if "blob=" in url and "blob" not in blob_holder:
                    blob_holder["blob"] = url.split("blob=")[1].split("&")[0]
                    print(f"\n*** CAPTURED BLOB ({len(blob_holder['blob'])} chars) ***")

        page.on("request", on_request)
        await page.goto(SIGNUP_URL, wait_until="load")

        deadline = minutes * 60
        waited = 0.0
        while waited < deadline and "blob" not in blob_holder:
            await page.wait_for_timeout(3000)
            waited += 3.0

        if "blob" not in blob_holder:
            print(f"\nNo blob captured in {minutes:.0f} minutes.")
            if arkose:
                print(f"({len(arkose)} Arkose requests seen, none carrying a blob:)")
                for url in arkose[:5]:
                    print("  ", url[:280])
            await session.close()
            return

        iframe = await page.evaluate(
            """() => {
                const f = document.querySelector(
                    'iframe[src*="arkoselabs"], iframe[title*="challenge"], '
                    + 'iframe[title*="Fun"], iframe[title*="Verification"], '
                    + 'iframe[title*="verification"]');
                return f ? f.src : null;
            }"""
        )
        Path("captured_blob.tmp").write_text(blob_holder["blob"], encoding="utf-8")
        print("Challenge iframe src:", (iframe or "not found")[:400])
        Path("captured_iframe.tmp").write_text(iframe or "", encoding="utf-8")
        print("\nSaved: captured_blob.tmp, captured_iframe.tmp")
        print("Solve it with: python examples/solve_with_blob.py")
        await session.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--minutes", type=float, default=5.0, help="capture window")
    asyncio.run(run(parser.parse_args().minutes))
