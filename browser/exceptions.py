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


class ClockNotAuthorizedError(BrowserError):
    """A simulated page clock was asked for outside a test environment."""


class UnknownProfileError(BrowserError):
    """No persistent profile has that name."""


class ProfileInUseError(BrowserError):
    """A profile's browser is still running, or its files are locked."""
