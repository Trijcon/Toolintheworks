"""Roblox-specific exceptions.

They derive from :class:`~browser.exceptions.BrowserError` so the CLI can
still catch every browser-related failure with one base class.
"""

from browser.exceptions import BrowserError


class RobloxError(BrowserError):
    """Base exception for Roblox-specific errors."""


class LoginError(RobloxError):
    """Raised when the login flow cannot reach a settled outcome."""


class InvalidCredentialsError(LoginError):
    """Raised when Roblox rejects the supplied credentials."""


class LoginBlockedError(LoginError):
    """Raised when Roblox answers the login attempt with a captcha challenge."""
