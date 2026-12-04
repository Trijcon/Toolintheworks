"""Tests for the Capzy PerimeterX solver (offline, scripted transport)."""

import asyncio

import pytest

from captcha.capzy_client import CapzyClient
from captcha.exceptions import CaptchaTaskError, CaptchaTimeoutError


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


READY = {
    "errorId": 0,
    "status": "ready",
    "solution": {
        "token": "px3-token-value",
        "cookies": [{"name": "_px3", "value": "px3-token-value", "domain": ".roblox.com", "path": "/"}],
        "userAgent": "Mozilla/5.0 SolverUA/1.0",
    },
}


def make_client(responses, **kwargs) -> tuple[CapzyClient, FakeTransport]:
    transport = FakeTransport(responses)
    client = CapzyClient(
        api_key="capzy_test",
        poll_interval_s=0.0,
        transport=transport,
        **kwargs,
    )
    return client, transport


def test_missing_key_rejected():
    with pytest.raises(CaptchaTaskError):
        CapzyClient(api_key="")


def test_solve_returns_token_cookies_and_user_agent():
    client, transport = make_client([{"errorId": 0, "taskId": "t1"}, READY])
    solution = asyncio.run(client.solve_perimeterx("https://www.roblox.com/createaccount"))
    assert solution.token == "px3-token-value"
    assert solution.cookies[0]["name"] == "_px3"
    assert solution.user_agent == "Mozilla/5.0 SolverUA/1.0"

    create_url, create_payload = transport.requests[0]
    assert create_url.endswith("/createTask")
    assert create_payload["clientKey"] == "capzy_test"
    task = create_payload["task"]
    assert task["type"] == "AntiPerimeterXTask"
    assert task["websiteURL"] == "https://www.roblox.com/createaccount"

    poll_url, poll_payload = transport.requests[1]
    assert poll_url.endswith("/getTaskResult")
    assert poll_payload["taskId"] == "t1"


def test_proxy_dict_converted_to_task_fields():
    client, transport = make_client(
        [{"errorId": 0, "taskId": "t"}, READY]
    )
    proxy = {"server": "http://user:secret@residential.example.com:8080"}
    asyncio.run(client.solve_perimeterx("https://www.roblox.com/createaccount", proxy=proxy))
    task = transport.requests[0][1]["task"]
    assert task["proxyType"] == "http"
    assert task["proxyAddress"] == "residential.example.com"
    assert task["proxyPort"] == 8080
    assert task["proxyLogin"] == "user"
    assert task["proxyPassword"] == "secret"


def test_optional_identifiers_forwarded():
    client, transport = make_client([{"errorId": 0, "taskId": "t"}, READY])
    asyncio.run(
        client.solve_perimeterx(
            "https://www.roblox.com/createaccount",
            pxvid="vid-123",
            px_app_id="PXzC5j78di",
            pxhd="hd-cookie",
        )
    )
    task = transport.requests[0][1]["task"]
    assert task["uuid"] == "vid-123"
    assert task["pxAppId"] == "PXzC5j78di"
    assert task["_pxhd"] == "hd-cookie"


def test_api_error_raises():
    client, _ = make_client(
        [{"errorId": 1, "errorCode": "ERROR_INVALID_PARAMS", "errorDescription": "bad"}]
    )
    with pytest.raises(CaptchaTaskError, match="ERROR_INVALID_PARAMS"):
        asyncio.run(client.solve_perimeterx("https://www.roblox.com/createaccount"))


def test_timeout_when_never_ready():
    client, _ = make_client(
        [{"errorId": 0, "taskId": "t"}, {"errorId": 0, "status": "processing"}],
        solve_timeout_s=0.05,
    )
    with pytest.raises(CaptchaTimeoutError):
        asyncio.run(client.solve_perimeterx("https://www.roblox.com/createaccount"))


def test_ready_without_cookies_raises():
    client, _ = make_client(
        [
            {"errorId": 0, "taskId": "t"},
            {"errorId": 0, "status": "ready", "solution": {}},
        ]
    )
    with pytest.raises(CaptchaTaskError, match="without PX cookies"):
        asyncio.run(client.solve_perimeterx("https://www.roblox.com/createaccount"))
