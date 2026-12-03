"""Proxy pool with rotation and sticky identity binding.

Jobs that talk to the outside world should each go through their own IP.
The pool holds a list of proxy URLs and hands them out under one of two
policies:

- **round_robin**: every acquire returns the next alive proxy.
- **sticky** (default): the same key (e.g. a job's identity/account id)
  always binds to the same proxy, so one identity keeps one IP across
  runs. If the bound proxy dies, the key rebinds to the next alive one.

Dead proxies (``mark_dead``) leave the rotation immediately; when nothing
is alive left the pool raises :class:`NoProxyAvailableError` instead of
silently reusing a burned IP.

:meth:`ProxyPool.as_playwright` converts an entry to Playwright's
``proxy=`` context option, so a session is launched through a pool entry
with ``manager.new_session(proxy=pool.as_playwright(entry))``.
"""

import logging
from dataclasses import dataclass
from urllib.parse import urlparse

from .exceptions import FleetError, NoProxyAvailableError

logger = logging.getLogger(__name__)


@dataclass
class ProxyEntry:
    """One proxy and its liveness state."""

    url: str
    server: str
    username: str | None
    password: str | None
    alive: bool = True

    @property
    def label(self) -> str:
        """URL with credentials stripped - safe for logs."""
        return self.server


class ProxyPool:
    """Hands out proxies round-robin or sticky per key; tracks liveness."""

    def __init__(self, proxies: list[str], policy: str = "sticky"):
        if policy not in ("sticky", "round_robin"):
            raise ValueError(f"policy must be 'sticky' or 'round_robin', got {policy!r}.")
        self.policy = policy
        self._entries: dict[str, ProxyEntry] = {}
        for raw in proxies:
            entry = _parse_proxy(raw)
            if entry.url in self._entries:
                logger.debug("Duplicate proxy %s ignored.", entry.label)
                continue
            self._entries[entry.url] = entry
        self._robin_index = 0
        self._bindings: dict[str, ProxyEntry] = {}

    def acquire(self, key: str | None = None) -> ProxyEntry:
        """Return an alive proxy, binding sticky keys on first use.

        Raises NoProxyAvailableError when every proxy is dead.
        """
        if not self._entries:
            raise NoProxyAvailableError("The proxy pool is empty.")
        if self.policy == "sticky" and key is not None:
            bound = self._bindings.get(key)
            if bound is not None and bound.alive:
                return bound
            if bound is not None:
                logger.warning(
                    "Sticky proxy %s for key %r is dead; rebinding.", bound.label, key
                )
            entry = self._next_alive()
            self._bindings[key] = entry
            return entry
        return self._next_alive()

    def mark_dead(self, entry: ProxyEntry) -> None:
        """Remove a proxy from rotation after a failure implicating its IP."""
        found = self._entries.get(entry.url)
        if found is None:
            logger.debug("mark_dead ignored unknown proxy %s.", entry.label)
            return
        found.alive = False
        logger.warning("Proxy %s marked dead (%d alive).", found.label, self.alive_count)

    @property
    def alive_count(self) -> int:
        return sum(1 for e in self._entries.values() if e.alive)

    def stats(self) -> dict[str, int]:
        return {"total": len(self._entries), "alive": self.alive_count}

    def _next_alive(self) -> ProxyEntry:
        entries = list(self._entries.values())
        for _ in range(len(entries)):
            entry = entries[self._robin_index % len(entries)]
            self._robin_index += 1
            if entry.alive:
                return entry
        raise NoProxyAvailableError(
            f"All {len(entries)} proxies are marked dead."
        )


def _parse_proxy(raw: str) -> ProxyEntry:
    """Parse scheme://[user:pass@]host:port into a ProxyEntry."""
    raw = raw.strip()
    parsed = urlparse(raw if "://" in raw else f"http://{raw}")
    if not parsed.hostname or not parsed.port:
        raise ValueError(f"Cannot parse proxy {raw!r}: need host and port.")
    server = f"{parsed.scheme or 'http'}://{parsed.hostname}:{parsed.port}"
    return ProxyEntry(
        url=raw,
        server=server,
        username=parsed.username,
        password=parsed.password,
    )


def as_playwright(entry: ProxyEntry) -> dict:
    """Playwright ``proxy=`` context option for a pool entry."""
    option: dict = {"server": entry.server}
    if entry.username is not None:
        option["username"] = entry.username
    if entry.password is not None:
        option["password"] = entry.password
    return option
