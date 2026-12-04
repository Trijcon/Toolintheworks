"""Fleet-wide exceptions.

They derive from :class:`~browser.exceptions.BrowserError` so the CLI can
still catch every automation failure with one base class.
"""

from browser.exceptions import BrowserError


class FleetError(BrowserError):
    """Base exception for the job fleet."""


class UnknownJobKindError(FleetError):
    """No handler is registered for a job's kind."""


class StoreError(FleetError):
    """The job store could not be opened or updated."""


class NoProxyAvailableError(FleetError):
    """Every proxy in the pool is marked dead (or the pool is empty)."""
