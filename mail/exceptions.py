"""Temp-mail exceptions.

They derive from :class:`~browser.exceptions.BrowserError` so the CLI can
still catch every automation failure with one base class.
"""

from browser.exceptions import BrowserError


class MailError(BrowserError):
    """Base exception for temp-mail errors."""


class MailAccountError(MailError):
    """The mail service rejected an account/token request."""


class MailTimeoutError(MailError):
    """No matching message arrived within the configured time budget."""
