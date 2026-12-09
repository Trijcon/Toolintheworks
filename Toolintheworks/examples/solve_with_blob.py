"""Solve Roblox's FunCaptcha using a previously captured blob.

Pair with capture_captcha_blob.py: it writes captured_blob.tmp; this
script submits the real solve task with the blob attached (REQUIRED -
without it 2Captcha returns ERROR_CAPTCHA_UNSOLVABLE) and prints the token.

Costs one captcha solve from your 2Captcha balance (~$0.003).
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from captcha.client import TwoCaptchaClient, resolve_api_key


async def run() -> None:
    blob_path = Path("captured_blob.tmp")
    if not blob_path.exists():
        print("No captured_blob.tmp found - run capture_captcha_blob.py first.")
        return
    blob = blob_path.read_text(encoding="utf-8").strip()
    key = resolve_api_key()
    if not key:
        print("Set TWOCAPTCHA_API_KEY in .env first.")
        return

    client = TwoCaptchaClient(api_key=key, poll_interval_s=10.0, solve_timeout_s=300.0)
    print("Submitting FunCaptcha task with blob...")
    token = await client.solve_funcaptcha(
        "https://www.roblox.com/createaccount",
        subdomain="roblox-api.arkoselabs.com",
        blob_data=blob,
    )
    print(f"SOLVED: token ({len(token)} chars): {token[:60]}...")
    Path("captured_token.tmp").write_text(token, encoding="utf-8")
    print("Saved to captured_token.tmp")


if __name__ == "__main__":
    asyncio.run(run())
