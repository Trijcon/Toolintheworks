"""Tests for config: defaults, env overrides, validation, optional credentials."""

import pytest

from browser.exceptions import UnsupportedBrowserError
from config import BrowserConfig, Credentials, load_browser_config, load_credentials

_ENV_KEYS = (
    "BROWSER_TYPE",
    "BROWSER_HEADLESS",
    "BROWSER_TIMEOUT",
    "ROBLOX_USERNAME",
    "ROBLOX_EMAIL",
    "ROBLOX_PASSWORD",
)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


def test_defaults_work_without_any_environment():
    assert load_browser_config() == BrowserConfig(
        browser_type="chromium", headless=False, timeout_ms=30000
    )


def test_environment_overrides_are_applied(monkeypatch):
    monkeypatch.setenv("BROWSER_TYPE", "Firefox")
    monkeypatch.setenv("BROWSER_HEADLESS", "true")
    monkeypatch.setenv("BROWSER_TIMEOUT", "12345")
    config = load_browser_config()
    assert config.browser_type == "firefox"
    assert config.headless is True
    assert config.timeout_ms == 12345


def test_invalid_browser_type_raises(monkeypatch):
    monkeypatch.setenv("BROWSER_TYPE", "safari")
    with pytest.raises(UnsupportedBrowserError):
        load_browser_config()


@pytest.mark.parametrize("raw", ["abc", "0", "-5"])
def test_invalid_timeout_raises(monkeypatch, raw):
    monkeypatch.setenv("BROWSER_TIMEOUT", raw)
    with pytest.raises(ValueError):
        load_browser_config()


def test_empty_timeout_falls_back_to_default(monkeypatch):
    monkeypatch.setenv("BROWSER_TIMEOUT", "")
    assert load_browser_config().timeout_ms == 30000


@pytest.mark.parametrize(
    "raw,expected",
    [("true", True), ("0", False), ("YES", True), ("off", False), ("1", True)],
)
def test_headless_parsing(monkeypatch, raw, expected):
    monkeypatch.setenv("BROWSER_HEADLESS", raw)
    assert load_browser_config().headless is expected


def test_invalid_headless_raises(monkeypatch):
    monkeypatch.setenv("BROWSER_HEADLESS", "maybe")
    with pytest.raises(ValueError):
        load_browser_config()


def test_credentials_are_optional_by_default():
    creds = load_credentials()
    assert creds == Credentials(username="", email="", password="")
    assert creds.is_complete is False


def test_credentials_are_read_with_the_correct_spelling(monkeypatch):
    monkeypatch.setenv("ROBLOX_EMAIL", "user@example.com")
    monkeypatch.setenv("ROBLOX_PASSWORD", "secret")
    creds = load_credentials()
    assert creds.email == "user@example.com"
    assert creds.password == "secret"
    assert creds.is_complete is True


def test_username_is_read_and_counts_as_identity(monkeypatch):
    monkeypatch.setenv("ROBLOX_USERNAME", "player1")
    monkeypatch.setenv("ROBLOX_PASSWORD", "secret")
    creds = load_credentials()
    assert creds.username == "player1"
    assert creds.is_complete is True


def test_password_without_identity_is_incomplete(monkeypatch):
    monkeypatch.setenv("ROBLOX_PASSWORD", "secret")
    assert load_credentials().is_complete is False
