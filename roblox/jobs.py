"""Roblox flows packaged as fleet job handlers.

These handlers let a WorkerPool run Roblox flows as jobs. Results are plain
JSON-serializable dicts - the fleet stores them in its ledger, so they must
never contain credentials (passwords are consumed, never returned; results
carry only user id, username, and status).

Register them on a pool:

    from fleet import WorkerPool
    from roblox.jobs import HANDLERS

    pool = WorkerPool(store, handlers=HANDLERS, concurrency=3)
"""

import logging
from pathlib import Path

from browser.manager import BrowserManager
from config import load_browser_config
from roblox.auth import (
    DEFAULT_STATE_PATH,
    is_logged_in,
    login,
    save_login_state,
)
from roblox.exceptions import LoginError
from roblox.username import UsernameValidator, find_available

logger = logging.getLogger(__name__)


async def check_username_job(payload: dict) -> dict:
    """Validate one username against Roblox's public signup API."""
    username = (payload.get("username") or "").strip()
    if not username:
        return {"username": "", "usable": False, "error": "payload missing 'username'"}
    check = await UsernameValidator().check(username)
    return {
        "username": check.username,
        "code": check.code,
        "message": check.message,
        "usable": check.is_usable,
    }


async def find_username_job(payload: dict) -> dict:
    """Generate and validate candidates until one usable username is found."""
    max_attempts = int(payload.get("max_attempts", 20))
    check = await find_available(UsernameValidator(), max_attempts=max_attempts)
    return {"username": check.username, "usable": True}


async def login_account_job(payload: dict) -> dict:
    """Log into Roblox (resuming saved cookies when possible) and persist state.

    Payload keys: username (or email) + password DIRECTLY, or preferably
    ``credential_ref: "default"`` which resolves credentials from
    ROBLOX_USERNAME/EMAIL + ROBLOX_PASSWORD in the environment at runtime -
    so secrets never travel inside job payloads or sit in the ledger.
    Optional: state_path (per-identity cookie file).
    """
    username = (payload.get("username") or payload.get("email") or "").strip()
    password = payload.get("password") or ""
    credential_ref = payload.get("credential_ref")
    if credential_ref:
        if credential_ref != "default":
            return {"status": "error", "error": f"unknown credential_ref {credential_ref!r}"}
        from config import load_credentials

        creds = load_credentials()
        username = username or creds.username or creds.email
        password = password or creds.password
    state_path = payload.get("state_path", DEFAULT_STATE_PATH)
    if not username or not password:
        return {"status": "error", "error": "no credentials: pass username/password or credential_ref"}

    config = load_browser_config()
    async with BrowserManager(
        headless=config.headless,
        timeout_ms=config.timeout_ms,
        browser_type=config.browser_type,
    ) as manager:
        storage_state = state_path if Path(state_path).exists() else None
        session = await manager.new_session(storage_state=storage_state)
        try:
            existing = await is_logged_in(session)
            if existing is not None:
                await save_login_state(session, state_path)
                logger.info("Job login: resumed session for %s.", existing.username)
                return {
                    "status": "already_logged_in",
                    "user_id": existing.user_id,
                    "username": existing.username,
                }
            result = await login(session, username, password)
            await save_login_state(session, state_path)
            return {
                "status": "logged_in",
                "user_id": result.user_id,
                "username": result.username,
            }
        except LoginError as exc:
            # Re-raise as a plain Exception so the fleet records the failure
            # text without this module depending on pool internals; message
            # carries no credentials.
            raise RuntimeError(f"login failed: {exc}") from exc


HANDLERS = {
    "roblox.check_username": check_username_job,
    "roblox.find_username": find_username_job,
    "roblox.login": login_account_job,
}
