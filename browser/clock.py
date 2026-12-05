"""What a page's scripts see as the current time.

This is Playwright's Clock API (https://playwright.dev/docs/clock): a
page can be started at a chosen moment and moved forward, so
time-dependent logic - a session token that lapses after N days, a
"welcome back" banner - is tested without waiting.

Two clocks are out of its reach, by the browser's own design:

- the browser's clock: cookie lifetimes and cache entries age in real time
  (``browser.profiles.restore`` ages a saved cookie set separately);
- the server's clock: whatever a server stamps or times is real.

So a simulated age is visible to scripts running inside the page and to
nothing else. The tool keeps it that way and limits it to test
environments: :meth:`PageClock.for_visit` refuses to build a clock for a
run that visits anything but a local address, unless the caller states
that the environment is authorised for time-simulation tests.
"""

import ipaddress
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

from .exceptions import BrowserError, ClockNotAuthorizedError

logger = logging.getLogger(__name__)

_DURATION = re.compile(r"^(\d+(?:\.\d+)?)\s*(s|m|h|d)$", re.IGNORECASE)
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
_DURATION_EXAMPLES = "30d, 12h, 45m or 90s"


def parse_duration(text: str) -> timedelta:
    """``"30d"``, ``"12h"``, ``"45m"`` or ``"90s"`` -> timedelta."""
    match = _DURATION.match(str(text).strip())
    if match is None:
        raise ValueError(
            f"{text!r} is not a duration; write it like {_DURATION_EXAMPLES}."
        )
    return timedelta(seconds=float(match.group(1)) * _UNIT_SECONDS[match.group(2).lower()])


def format_duration(delta: timedelta) -> str:
    """Up to two units, zero ones left out: ``30d``, ``1d 2h``, ``5m 3s``, ``0s``."""
    units = (("d", 86400), ("h", 3600), ("m", 60), ("s", 1))
    values, remainder = [], max(int(delta.total_seconds()), 0)
    for symbol, size in units:
        values.append((symbol, remainder // size))
        remainder %= size
    # the first unit that is set - or seconds, when the duration is zero
    first = next((i for i, (_, amount) in enumerate(values) if amount), len(values) - 1)
    parts = [f"{amount}{symbol}" for symbol, amount in values[first:first + 2] if amount]
    return " ".join(parts) or "0s"


def parse_moment(text: str) -> datetime:
    """An ISO 8601 instant such as ``2026-06-01T12:00:00`` (UTC when no zone is given)."""
    raw = str(text).strip()
    try:
        moment = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError(
            f"{text!r} is not an ISO 8601 moment such as 2026-06-01T12:00:00."
        ) from exc
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def is_local(url: str) -> bool:
    """True when ``url`` points at this machine: 127.0.0.0/8, ::1 or ``localhost``."""
    try:
        host = urlparse(url).hostname or ""
    except ValueError:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@dataclass(frozen=True)
class PageClock:
    """The moment a page's clock starts."""

    start: datetime

    @classmethod
    def for_visit(
        cls,
        urls,
        *,
        created_at: float | None = None,
        age: timedelta | None = None,
        now=None,
        authorized: bool = False,
    ) -> "PageClock | None":
        """The clock for a run, or ``None`` when the run uses real time.

        ``age`` starts the page that long after the session began
        (``created_at``); ``now`` starts it at a given moment. Either way
        every URL of the run has to be a local address, unless
        ``authorized`` says the environment may be tested this way.
        """
        if age is None and now is None:
            return None
        if age is not None and now is not None:
            raise ValueError("Use either age or now, not both.")
        foreign = [url for url in urls if not is_local(url)]
        if foreign and not authorized:
            raise ClockNotAuthorizedError(
                "Simulated page time (--age / --now) is for test environments, and "
                f"{foreign[0]} is not a local address. Say the environment is "
                "authorized for time-simulation tests (--authorized) to use it there."
            )
        if now is not None:
            return cls(start=parse_moment(now) if isinstance(now, str) else now)
        if created_at is None:
            raise ValueError("An age needs the session's created_at.")
        return cls(start=datetime.fromtimestamp(created_at, timezone.utc) + age)

    async def install(self, page) -> None:
        """Start ``page`` at :attr:`start`. Call before its first navigation."""
        clock = getattr(page, "clock", None)
        if clock is None:
            raise BrowserError(
                "This installation of Playwright has no Clock API; 1.45 or "
                "newer is needed for simulated page time."
            )
        await clock.install(time=self.start)
        logger.info("Page clock starts at %s.", self.start.isoformat(timespec="seconds"))
