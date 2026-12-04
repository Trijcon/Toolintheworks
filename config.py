"""Configuration loading and validation.

Settings are read from environment variables (a .env file is loaded
automatically when present):

    BROWSER_TYPE      chromium | firefox | webkit   (default: chromium)
    BROWSER_HEADLESS  true/false                    (default: false)
    BROWSER_TIMEOUT   navigation timeout in ms      (default: 30000)
    ROBLOX_USERNAME   optional login username       (default: "")
    ROBLOX_EMAIL      optional login email          (default: "")
    ROBLOX_PASSWORD   optional login password       (default: "")
    TWOCAPTCHA_API_KEY optional 2Captcha key        (default: "")

Credentials are optional and kept separate from browser configuration.
Browser-only commands (`test`, `browser`) need none of them; `login` needs a
username or email plus the password; captcha solving needs the API key.
"""

import os
from dataclasses import dataclass

from browser.exceptions import UnsupportedBrowserError
from dotenv import load_dotenv

SUPPORTED_BROWSERS = ("chromium", "firefox", "webkit")

_TRUE_VALUES = ("1", "true", "yes", "on")
_FALSE_VALUES = ("0", "false", "no", "off")


@dataclass(frozen=True)
class BrowserConfig:
    """How the browser should be launched and how long to wait for pages."""

    browser_type: str = "chromium"
    headless: bool = False
    timeout_ms: int = 30000


@dataclass(frozen=True)
class Credentials:
    """Optional Roblox credentials. Needed by the login/signup flows only."""

    username: str = ""
    email: str = ""
    password: str = ""

    @property
    def is_complete(self) -> bool:
        """True when there is an identity (username or email) and a password."""
        return bool(self.password and (self.username or self.email))


@dataclass(frozen=True)
class ApiKeys:
    """Optional third-party service keys."""

    twocaptcha: str = ""

    @property
    def has_twocaptcha(self) -> bool:
        return bool(self.twocaptcha)


def _env(key: str, default: str = "") -> str:
    return os.environ.get(key, default).strip()


def _env_bool(key: str, default: bool) -> bool:
    raw = os.environ.get(key)
    if raw is None or raw.strip() == "":
        return default
    value = raw.strip().lower()
    if value in _TRUE_VALUES:
        return True
    if value in _FALSE_VALUES:
        return False
    raise ValueError(f"{key} must be a boolean ({'/'.join(_FALSE_VALUES + _TRUE_VALUES)}), got {raw!r}.")


def _env_int(key: str, default: int) -> int:
    raw = os.environ.get(key)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        raise ValueError(f"{key} must be an integer, got {raw!r}.") from None
    if value <= 0:
        raise ValueError(f"{key} must be a positive integer, got {value}.")
    return value


def load_browser_config() -> BrowserConfig:
    """Load and validate browser configuration from the environment."""
    load_dotenv()

    browser_type = _env("BROWSER_TYPE", "chromium").lower()
    if browser_type not in SUPPORTED_BROWSERS:
        raise UnsupportedBrowserError(
            f"BROWSER_TYPE {browser_type!r} is not supported. "
            f"Supported types: {', '.join(SUPPORTED_BROWSERS)}."
        )
    return BrowserConfig(
        browser_type=browser_type,
        headless=_env_bool("BROWSER_HEADLESS", False),
        timeout_ms=_env_int("BROWSER_TIMEOUT", 30000),
    )


def load_credentials() -> Credentials:
    """Load optional Roblox credentials.

    ``ROBLOX_PASSWORD`` (the previous ``ROBLX_PASSWORD`` variable was a typo
    and is no longer read).
    """
    load_dotenv()
    return Credentials(
        username=_env("ROBLOX_USERNAME"),
        email=_env("ROBLOX_EMAIL"),
        password=_env("ROBLOX_PASSWORD"),
    )


def load_api_keys() -> ApiKeys:
    """Load optional service keys (TWOCAPTCHA_API_KEY)."""
    load_dotenv()
    return ApiKeys(twocaptcha=_env("TWOCAPTCHA_API_KEY"))


if __name__ == "__main__":
    load_browser_config()
    load_credentials()
    print("Configuration loaded successfully.")
