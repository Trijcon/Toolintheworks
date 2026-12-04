"""PerimeterX pre-flight: server-side solve + clearance for signup.

With CAPZY_API_KEY + PROXY_URL configured, solves the HUMAN/PerimeterX
challenge through your residential proxy BEFORE navigation and returns
the session setup needed to load the signup form clean:

    {"proxy": {...}, "user_agent": "...", "cookies": [...]}

The browser session must be created with this exact proxy and UA (clearance
is bound to both).

Not configured -> returns None: a caller running where a person could
handle a challenge may continue without clearance.
Configured but the solve failed -> raises ClearanceUnavailableError. The
caller must stop: continuing would load the signup from this machine's
own IP, which is exactly what the proxy was configured to avoid.
"""

import logging
import os
import random
import re

from captcha.capzy_client import CapzyClient
from dotenv import load_dotenv
from fleet.proxies import _parse_proxy as parse_proxy_url
from fleet.proxies import as_playwright

logger = logging.getLogger(__name__)

SIGNUP_URL = "https://www.roblox.com/createaccount"


class ClearanceUnavailableError(RuntimeError):
    """The solver is configured but produced no clearance."""


async def solve_signup_clearance(signup_url: str = SIGNUP_URL) -> dict | None:
    """Solve PX for the signup page.

    Returns {"proxy": <playwright proxy dict>, "user_agent": str,
    "cookies": [...]} on success, or None when the solver is not
    configured. Raises ClearanceUnavailableError when it is configured
    but the solve failed.
    """
    load_dotenv()
    api_key = os.environ.get("CAPZY_API_KEY", "").strip()
    proxy_url = os.environ.get("PROXY_URL", "").strip()
    if not api_key or not proxy_url:
        logger.info("PX pre-solve skipped: CAPZY_API_KEY/PROXY_URL not configured")
        return None

    # fresh sticky-session id each run -> fresh residential exit IP
    fresh = re.sub(
        r"session-[A-Za-z0-9]+",
        "session-" + "".join(random.choices("abcdefghijkmnpqrstuvwxyz23456789", k=10)),
        proxy_url,
    )
    entry = parse_proxy_url(fresh)
    pw_proxy = as_playwright(entry)

    client = CapzyClient(api_key=api_key, poll_interval_s=5.0, solve_timeout_s=180.0)
    logger.info("PX pre-solve: solving via Capzy through the proxy...")
    try:
        solution = await client.solve_perimeterx(signup_url, proxy=pw_proxy)
    except Exception as exc:
        logger.warning("PX pre-solve failed (%s)", exc)
        raise ClearanceUnavailableError(
            f"PerimeterX solve failed ({exc})") from exc

    logger.info("PX pre-solve: solved (%d cookies)", len(solution.cookies))
    return {
        "proxy": pw_proxy,
        "user_agent": solution.user_agent,
        "cookies": solution.cookies,
    }
