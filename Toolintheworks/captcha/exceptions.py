"""Captcha-solving exceptions.

They derive from :class:`~browser.exceptions.BrowserError` so the CLI can
still catch every automation failure with one base class.
"""

from browser.exceptions import BrowserError


class CaptchaError(BrowserError):
    """Base exception for captcha-solving errors."""


class CaptchaTaskError(CaptchaError):
    """The captcha service rejected a task (bad key, no balance, ...)."""


class CaptchaTimeoutError(CaptchaError):
    """The captcha was not solved within the configured time budget."""
