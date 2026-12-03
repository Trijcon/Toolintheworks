"""Custom exceptions for browser management.

All browser-specific errors derive from :class:`BrowserError` so callers can
catch a single base class while still handling specific failures.
"""


class BrowserError(Exception):
    """Base exception for browser-related errors."""


class BrowserLaunchError(BrowserError):
    """Raised when Playwright or the browser cannot be launched."""


class UnsupportedBrowserError(BrowserError):
    """Raised when an unsupported browser type is requested."""


class NavigationError(BrowserError):
    """Raised when page navigation fails."""


class NavigationTimeoutError(NavigationError):
    """Raised when page navigation exceeds its timeout."""


class InvalidURLError(NavigationError):
    """Raised when navigation is given an invalid URL."""


class ContextClosedError(BrowserError):
    """Raised when an operation uses a closed browser context."""
