"""Roblox login helper.

Needs to be improved (WIP)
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


DEFAULT_SELECTORS = {
    "username_input": "#login-username",
    "password_input": "#login-password",
    "submit_button": [
        '#login-form button[type="submit"]',
        "#login-form button",
        'button[type="submit"]:has-text("Sign in")',
        "#login-button",
    ],
    "error_message": [
        "#login-password-description",
        "#login-username-description",
        ".content-system-alert",
    ],
    "captcha_challenge": [
        'iframe[src*="arkoselabs"]',
        'iframe[title*="FunCaptcha"]',
        'iframe[title*="challenge"]',
    ],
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
    captcha_token_provider=None,
) -> LoginResult:
    """Fill and submit the login form, then wait for a settled outcome.

    Args:
        captcha_token_provider: Optional async callable returning a solved
            captcha token (e.g. from the 2Captcha client). When a challenge
            appears and a provider is given, the token is solved and
            delivered to the page; without one, a challenge raises
            LoginBlockedError.

    Raises:
        InvalidCredentialsError: Roblox displayed a credentials error.
        LoginBlockedError: Roblox presented a captcha challenge and no
            provider is set - or the provider's token had no delivery point
            on the page.
        LoginError: no outcome was detected within ``timeout_ms``.
    """
    if not username or not password:
        raise LoginError("Username and password must not be empty.")
    sel = {**DEFAULT_SELECTORS, **(selectors or {})}

    # Roblox increasingly answers form submissions with JSON and an HTTP
    # status instead of re-rendering the page (observed 2026-12-08: the
    # login POST returned 403 with an errors body, on every network path,
    # and no page text change). Reading that response is the difference
    # between "rejected for a reason" and "no outcome detected".
    login_verdict: dict = {}

    def _on_response(response):
        request = response.request
        if request.method == "POST" and "/v2/login" in response.url:
            login_verdict["response"] = response

    target = page if page is not None else await session.new_page()
    target.context.on("response", _on_response)
    logger.info("Opening login page for %s.", username)
    await session.navigate(LOGIN_URL, page=target)
    await target.fill(sel["username_input"], username)
    await target.fill(sel["password_input"], password)
    await _submit(target, sel["submit_button"])
    logger.info("Login form submitted; waiting for an outcome.")

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_ms / 1000
    delivered_captcha = False
    while True:
        current = await is_logged_in(session)
        if current is not None:
            logger.info("Login succeeded for %s (id %s).", current.username, current.user_id)
            return current

        error_text = await _first_alert_text(target, sel["error_message"])
        if error_text:
            raise InvalidCredentialsError(f"Roblox rejected the credentials: {error_text}")

        if await _any_match(target, sel["captcha_challenge"]) is not None:
            if captcha_token_provider is None:
                raise LoginBlockedError(
                    "Roblox presented a captcha challenge; "
                    "automated login needs the captcha module."
                )
            if delivered_captcha:
                raise LoginBlockedError(
                    "A captcha challenge reappeared even after a token was delivered."
                )
            logger.info("Captcha challenge detected; requesting a token from the solver.")
            token = await captcha_token_provider()
            if not await _deliver_captcha_token(target, token):
                raise LoginBlockedError(
                    "Solver produced a token, but no known token delivery point "
                    "exists on the page; cannot hand the token to Roblox."
                )
            logger.info("Captcha token delivered; continuing to poll for the outcome.")
            delivered_captcha = True
            if loop.time() >= deadline:
                raise LoginError(
                    f"No login outcome within {timeout_ms}ms (still on {target.url})."
                )
            await asyncio.sleep(poll_interval_s)
            continue

        if loop.time() >= deadline:
            verdict = login_verdict.get("response")
            if verdict is not None and verdict.status in (400, 401, 403):
                # the server processed the submission and rejected it with a
                # machine-readable reason: report THAT, not "no outcome"
                body = ""
                try:
                    body = (await verdict.text())[:300]
                except Exception:
                    pass
                lowered = body.lower()
                if "invalid" in lowered or "credentials" in lowered:
                    raise InvalidCredentialsError(
                        f"Roblox rejected the credentials (HTTP {verdict.status}): {body}")
                raise LoginError(
                    f"Login rejected with HTTP {verdict.status}: {body or '(unreadable body)'}"
                )
            raise LoginError(
                f"No login outcome within {timeout_ms}ms (still on {target.url})."
            )
        await asyncio.sleep(poll_interval_s)


async def _deliver_captcha_token(page, token: str) -> bool:
    """Deliver a solved Arkose token to the page, if a delivery point exists.

  
    """
    return bool(
        await page.evaluate(
            """(token) => {
                if (typeof window.__arkose_enforcement_callback === 'function') {
                    window.__arkose_enforcement_callback({token});
                    return 'callback';
                }
                const input = document.querySelector('input[name="arkoseToken"], input[name="fc-token"]');
                if (input) { input.value = token; return 'input'; }
                return null;
            }""",
            token,
        )
    )


async def _submit(page, spec) -> None:
    """Click the first matching submit candidate; fall back to Enter."""
    if isinstance(spec, str):
        spec = [spec]
    for selector in spec:
        element = await page.query_selector(selector)
        if element is not None:
            await element.click()
            return
    # The button was not found in any rendering; the form also submits when
    # Enter is pressed inside the password field.
    logger.debug("No submit button matched; pressing Enter instead.")
    await page.press(DEFAULT_SELECTORS["password_input"], "Enter")


async def _any_match(page, spec):
    """Return the first element matching any candidate selector, else None."""
    if isinstance(spec, str):
        spec = [spec]
    for selector in spec:
        element = await page.query_selector(selector)
        if element is not None:
            return element
    return None


async def _first_alert_text(page, spec) -> str:
    """Non-empty text of the first alert element, or '' when all are blank.

    The alert elements are always present in the DOM; only their text marks
    an actual error.
    """
    if isinstance(spec, str):
        spec = [spec]
    for selector in spec:
        element = await page.query_selector(selector)
        if element is None:
            continue
        text = ((await element.text_content()) or "").strip()
        if text:
            return text
    return ""


async def save_login_state(session: Session, path: str = DEFAULT_STATE_PATH) -> dict:
    """Persist the session's cookies/origins so future launches can resume."""
    state = await session.storage_state(path=path)
    logger.info("Saved login state to %s.", path)
    return state
