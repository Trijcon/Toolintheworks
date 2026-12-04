"""Roblox integration package: login, session state, usernames, and flows."""

from .auth import DEFAULT_STATE_PATH, LOGIN_URL, LoginResult, is_logged_in, login, save_login_state
from .exceptions import (
    InvalidCredentialsError,
    LoginBlockedError,
    LoginError,
    RobloxError,
)
from .username import UsernameCheck, UsernameValidator, find_available, generate

__all__ = [
    "DEFAULT_STATE_PATH",
    "LOGIN_URL",
    "LoginResult",
    "is_logged_in",
    "login",
    "save_login_state",
    "InvalidCredentialsError",
    "LoginBlockedError",
    "LoginError",
    "RobloxError",
    "UsernameCheck",
    "UsernameValidator",
    "find_available",
    "generate",
]
