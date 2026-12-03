"""Roblox login and session-state helpers.

The login flow fills the standard login form, submits it, then polls for a
settled outcome: success (the authenticated API answers with a user id), an
error message (bad credentials), or a captcha challenge. The primary success
signal is Roblox's own authenticated endpoint, not page text, because the
site's DOM changes more often than its APIs.

Login state is persisted through Playwright's storage_state so a saved
session can be resumed without logging in again. A state file contains the
.ROBLOSECURITY session cookie - treat it like a password and never commit it.
"""

import asyncio
import logging
from dataclasses import dataclass

from browser.session import Session

from .exceptions import InvalidCredentialsError, LoginBlockedError, LoginError

logger = logging.getLogger(__name__)

LOGIN_URL = "https://www.roblox.com/login"
AUTHENTICATED_API = "https://users.roblox.com/v1/users/authenticated"

# Where the login state (cookies) is stored by the CLI flows.
DEFAULT_STATE_PATH = "roblox_state.json"

# Default selectors for the Roblox login page. They can be overridden per
# call; verify them against the live site when the DOM changes.
DEFAULT_SELECTORS = {
    "username_input": "#login-username",
    "password_input": "#login-password",
    "submit_button": "#login-button",
    "error_message": "#login-form .form-error-message",
    "captcha_challenge": 'iframe[src*="arkoselabs"]',
}

_POLL_INTERVAL_S = 1.0


@dataclass(frozen=True)
class LoginResult:
    """Successful login or authenticated-session check."""

    user_id: int
    username: str


async def is_logged_in(session: Session) -> LoginResult | None:
    """Return a LoginResult when the session's cookies authenticate, else None."""
    try:
        response = await session.context.request.get(AUTHENTICATED_API)
    except Exception as exc:
        logger.warning("Authenticated check failed: %s", exc)
        return None
    if getattr(response, "status", None) != 200:
        return None
    try:
        data = await response.json()
    except Exception as exc:
        logger.warning("Could not parse authenticated response: %s", exc)
        return None
    user_id = data.get("id")
    if user_id is None:
        return None
    return LoginResult(user_id=user_id, username=data.get("name", ""))


async def login(
    session: Session,
    username: str,
    password: str,
    *,
    page=None,
    selectors: dict | None = None,
    timeout_ms: int = 20000,
    poll_interval_s: float = _POLL_INTERVAL_S,
) -> LoginResult:
    """Fill and submit the login form, then wait for a settled outcome.

    Raises:
        InvalidCredentialsError: Roblox displayed its credentials error.
        LoginBlockedError: Roblox presented a captcha challenge; automated
            login needs the captcha module (2Captcha) to solve it.
        LoginError: no outcome was detected within ``timeout_ms``.
    """
    if not username or not password:
        raise LoginError("Username and password must not be empty.")
    sel = {**DEFAULT_SELECTORS, **(selectors or {})}

    target = page if page is not None else await session.new_page()
    logger.info("Opening login page for %s.", username)
    await session.navigate(LOGIN_URL, page=target)
    await target.fill(sel["username_input"], username)
    await target.fill(sel["password_input"], password)
    await target.click(sel["submit_button"])
    logger.info("Login form submitted; waiting for an outcome.")

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_ms / 1000
    while True:
        current = await is_logged_in(session)
        if current is not None:
            logger.info("Login succeeded for %s (id %s).", current.username, current.user_id)
            return current

        if await target.query_selector(sel["error_message"]) is not None:
            raise InvalidCredentialsError("Roblox rejected the supplied credentials.")

        if await target.query_selector(sel["captcha_challenge"]) is not None:
            raise LoginBlockedError(
                "Roblox presented a captcha challenge; "
                "automated login needs the captcha module."
            )

        if loop.time() >= deadline:
            raise LoginError(
                f"No login outcome within {timeout_ms}ms (still on {target.url})."
            )
        await asyncio.sleep(poll_interval_s)


async def save_login_state(session: Session, path: str = DEFAULT_STATE_PATH) -> dict:
    """Persist the session's cookies/origins so future launches can resume."""
    state = await session.storage_state(path=path)
    logger.info("Saved login state to %s.", path)
    return state
