"""Capture Roblox's Arkose challenge parameters — v2 (deep capture).

Like capture_captcha_blob.py, but watches more places the data[blob] can
hide, because the challenge modal can appear without the blob ever being
in a request URL:
  - every request URL AND POST body
  - the challenge iframe src (carries the Arkose public key)
  - the page's JS config (window-level enforcement objects)

Run it, fill the signup form manually, stop at the puzzle. Nothing is
submitted; the browser closes after capture or timeout.
"""

import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from browser.manager import BrowserManager

SIGNUP_URL = "https://www.roblox.com/createaccount"


async def run(minutes: float) -> None:
    print("=" * 64)
    print("Fill the signup form with THROWAWAY data, click Sign Up, and")
    print("STOP at the 'Verify you're human' puzzle. Capture is automatic.")
    print("=" * 64)

    async with BrowserManager(headless=False, timeout_ms=30000) as mgr:
        session = await mgr.new_session()
        page = await session.new_page()

        captured: dict[str, str] = {}

        def save(kind: str, value: str) -> None:
            if kind not in captured and value:
                captured[kind] = value
                print(f"\n*** CAPTURED {kind} ({len(value)} chars) ***")
                if kind == "blob":
                    print(value[:120])

        def on_request(req):
            url = req.url
            if "arkose" in url.lower():
                save("arkose_url", url[:500])
            try:
                body = req.post_data or ""
            except Exception:
                body = ""
            if "blob" in body and "blob" not in captured:
                # Extract the blob value from a POST body if present.
                for marker in ('"blob":"', "data%5Bblob%5D=", "data[blob]="):
                    if marker in body:
                        blob = body.split(marker, 1)[1].split('"')[0].split("&")[0]
                        save("blob", blob)
                        break
                else:
                    save("post_body", body[:2000])

        page.on("request", on_request)

        async def poll_page():
            while waited < deadline and len(captured) < 2:
                state = await page.evaluate(
                    """() => {
                        const f = document.querySelector('iframe[src*="arkoselabs"], iframe[title*="challenge"], iframe[title*="Fun"], iframe[title*="Verification"], iframe[title*="verification"]');
                        const cfg = {};
                        for (const k of Object.keys(window)) {
                            if (/arkose|enforcement/i.test(k)) {
                                try { cfg[k] = JSON.stringify(window[k]).slice(0, 2000); } catch (e) {}
                            }
                        }
                        let htmlBlob = null;
                        const m = document.documentElement.innerHTML.match(/data%5Bblob%5D=([^&"'\\s]+)|"blob":"([^"]+)"/);
                        if (m) htmlBlob = m[1] || m[2];
                        return {iframe: f ? f.src : null, cfg, htmlBlob};
                    }"""
                )
                if state:
                    if state.get("iframe"):
                        save("iframe_src", state["iframe"])
                    if state.get("htmlBlob"):
                        save("blob", state["htmlBlob"])
                    for k, v in (state.get("cfg") or {}).items():
                        save(f"cfg_{k}", v)
                await page.wait_for_timeout(2000)

        waited = 0.0
        deadline = minutes * 60
        poll_task = asyncio.create_task(poll_page())
        await page.goto(SIGNUP_URL, wait_until="load")

        while waited < deadline and "blob" not in captured and "iframe_src" not in captured:
            await page.wait_for_timeout(3000)
            waited += 3.0

        poll_task.cancel()
        if captured:
            Path("captured_blob.tmp").write_text(captured.get("blob", ""), encoding="utf-8")
            Path("captured_iframe.tmp").write_text(captured.get("iframe_src", ""), encoding="utf-8")
            Path("captured_debug.json").write_text(json.dumps(captured, indent=2)[:10000], encoding="utf-8")
            print("\nSaved:", ", ".join(sorted(captured)), "-> captured_*.tmp / captured_debug.json")
        else:
            print(f"\nNothing captured in {minutes:.0f} minutes.")
        await session.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--minutes", type=float, default=5.0)
    asyncio.run(run(parser.parse_args().minutes))
