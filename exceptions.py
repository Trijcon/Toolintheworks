
class BrowserError(Exception):
    """Base exception for browser-related errors."""


class BrowserLaunchError(BrowserError):
    """Raised when a browser cannot be launched."""


class UnsupportedBrowserError(BrowserError):
    """Raised when an unsupported browser type is requested."""


class NavigationError(BrowserError):
    """Raised when page navigation fails."""


class NavigationTimeoutError(NavigationError):
    """Raised when page navigation exceeds its timeout."""


class ContextClosedError(BrowserError):
    """Raised when an operation uses a closed browser context."""
