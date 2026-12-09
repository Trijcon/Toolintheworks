"""Identities: per-job browser profiles and separate cookie stores.

An identity is one consistent "persona" for jobs: a fixed context profile
(user agent, locale, timezone, viewport, geolocation) plus its own storage
state file, so different identities keep different cookies and never see
each other's logins. Combined with the proxy pool's sticky binding, an
identity maps to one stable (IP, fingerprint, cookies) triple.

Identity definitions live in a JSON file so they persist between runs:

    {
      "identities": [
        {"id": "acct-1",
         "profile": {"user_agent": "...", "locale": "en-US", ...},
         "state_path": "states/acct-1.json"}
      ]
    }

:meth:`IdentityRegistry.session_kwargs` assembles everything
``BrowserManager.new_session(**kwargs)`` accepts - profile, proxy, and the
identity's saved storage state (included only when the file exists, since
Playwright rejects missing state paths).
"""

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path

from .proxies import ProxyEntry, as_playwright

logger = logging.getLogger(__name__)


@dataclass
class Identity:
    """One persona: stable profile plus its own cookie file."""

    id: str
    profile: dict = field(default_factory=dict)
    state_path: str | None = None

    def __post_init__(self):
        if not self.id:
            raise ValueError("Identity.id must not be empty.")


class IdentityRegistry:
    """Loads and persists identity definitions from a JSON file."""

    def __init__(self, path: str | None = None):
        self.path = path
        self._identities: dict[str, Identity] = {}
        if path is not None and Path(path).exists():
            self._load()

    def _load(self) -> None:
        data = json.loads(Path(self.path).read_text(encoding="utf-8"))
        for raw in data.get("identities", []):
            identity = Identity(
                id=raw["id"],
                profile=raw.get("profile", {}),
                state_path=raw.get("state_path"),
            )
            self._identities[identity.id] = identity
        logger.info("Loaded %d identities from %s.", len(self._identities), self.path)

    def save(self) -> None:
        if self.path is None:
            raise ValueError("IdentityRegistry was created without a path.")
        payload = {
            "identities": [
                {"id": i.id, "profile": i.profile, "state_path": i.state_path}
                for i in self._identities.values()
            ]
        }
        Path(self.path).write_text(json.dumps(payload, indent=2), encoding="utf-8")

    def add(self, identity: Identity) -> None:
        if identity.id in self._identities:
            raise ValueError(f"Identity {identity.id!r} already exists.")
        self._identities[identity.id] = identity

    def get(self, identity_id: str) -> Identity:
        if identity_id not in self._identities:
            raise KeyError(f"Unknown identity {identity_id!r}.")
        return self._identities[identity_id]

    @property
    def ids(self) -> list[str]:
        return list(self._identities)

    def session_kwargs(
        self,
        identity: Identity,
        proxy: ProxyEntry | None = None,
    ) -> dict:
        """Keyword arguments for BrowserManager.new_session for this identity.

        The identity's storage state is passed only when its file exists -
        Playwright rejects a missing state path, and a first-run identity
        simply starts with fresh cookies.
        """
        kwargs: dict = {**identity.profile}
        if proxy is not None:
            kwargs["proxy"] = as_playwright(proxy)
        if identity.state_path and Path(identity.state_path).exists():
            kwargs["storage_state"] = identity.state_path
        return kwargs
