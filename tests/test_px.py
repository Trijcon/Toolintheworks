"""Tests for PX pre-flight solve (fake Capzy transport, isolated env)."""

import asyncio
from pathlib import Path
import urllib.error

import pytest

from app.px import ClearanceUnavailableError, solve_signup_clearance
from captcha.capzy_client import CapzyClient

READY = {
    "errorId": 0,
    "status": "ready",
    "solution": {
        "token": "px3-token",
        "cookies": [{"name": "_px3", "value": "px3-token", "domain": ".roblox.com", "path": "/"}],
        "userAgent": "Mozilla/5.0 SolverUA/1.0",
    },
}

PROXY_URL = (
    "http://u1967537a57d205d4-zone-custom-session-testsession1:u1967537a57d205d4"
    "@na.proxy.2captcha.com:2334"
)


class FakeTransport:
    def __init__(self, responses):
        self.queue = list(responses)
        self.last: dict | None = None
        self.requests: list[tuple[str, dict]] = []

    async def post_json(self, url: str, payload: dict) -> dict:
        self.requests.append((url, payload))
        item = self.queue.pop(0) if self.queue else self.last
        if isinstance(item, Exception):
            raise item
        self.last = item
        return item


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    """Isolate from the repo .env and local environment."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CAPZY_API_KEY", raising=False)
    monkeypatch.delenv("PROXY_URL", raising=False)
    # load_dotenv walks up from the CALLING FILE (app/px.py) — chdir alone
    # cannot hide the repo .env from it
    monkeypatch.setattr("app.px.load_dotenv", lambda *a, **k: None)
    return monkeypatch


def make_client(monkeypatch, responses):
    transport = FakeTransport(responses)
    real = CapzyClient
    monkeypatch.setattr(
        "app.px.CapzyClient",
        lambda api_key, **k: real(api_key=api_key, transport=transport, **k),
    )
    return transport


def test_returns_none_when_unconfigured(isolated):
    assert asyncio.run(solve_signup_clearance()) is None


def test_solve_returns_proxy_ua_and_cookies(isolated):
    isolated.setenv("CAPZY_API_KEY", "capzy_test")
    isolated.setenv("PROXY_URL", PROXY_URL)
    transport = make_client(isolated, [{"errorId": 0, "taskId": "t1"}, READY])

    result = asyncio.run(solve_signup_clearance())
    assert result is not None
    assert result["user_agent"] == "Mozilla/5.0 SolverUA/1.0"
    assert result["cookies"][0]["name"] == "_px3"
    assert "na.proxy.2captcha.com" in result["proxy"]["server"]


def test_fresh_session_id_generated(isolated):
    isolated.setenv("CAPZY_API_KEY", "capzy_test")
    isolated.setenv("PROXY_URL", PROXY_URL)
    transport = make_client(isolated, [{"errorId": 0, "taskId": "t"}, READY])
    asyncio.run(solve_signup_clearance())
    login = transport.requests[0][1]["task"]["proxyLogin"]
    assert "session-testsession1" not in login  # rotated


def test_solve_failure_raises_so_the_caller_stops(isolated):
    """A configured solver that fails must not degrade into an unprotected
    attempt from the machine's own IP."""
    isolated.setenv("CAPZY_API_KEY", "capzy_test")
    isolated.setenv("PROXY_URL", PROXY_URL)
    make_client(isolated, [urllib.error.HTTPError("u", 502, "bad gateway", None, None)])

    with pytest.raises(ClearanceUnavailableError) as excinfo:
        asyncio.run(solve_signup_clearance())

    assert "502" in str(excinfo.value)
