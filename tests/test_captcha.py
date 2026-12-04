"""Tests for the 2Captcha client, using a scripted fake transport.

All tests are offline: real solves cost money, so the client is never
called live by the test suite.
"""

import asyncio

import pytest

from captcha.client import ROBLOX_PUBLIC_KEY, TwoCaptchaClient
from captcha.exceptions import CaptchaTaskError, CaptchaTimeoutError


class FakeTransport:
    """Replays queued JSON responses and records every request.

    The last queued response repeats forever, so endless "processing"
    sequences don't need a huge queue.
    """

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


def make_client(responses, **kwargs) -> tuple[TwoCaptchaClient, FakeTransport]:
    transport = FakeTransport(responses)
    client = TwoCaptchaClient(
        api_key="test-key",
        poll_interval_s=0.0,
        solve_timeout_s=kwargs.pop("solve_timeout_s", 60.0),
        transport=transport,
        **kwargs,
    )
    return client, transport


def test_missing_api_key_is_rejected():
    with pytest.raises(CaptchaTaskError):
        TwoCaptchaClient(api_key="")


def test_balance_returns_account_balance():
    client, transport = make_client([{"errorId": 0, "balance": 12.34}])
    assert asyncio.run(client.balance()) == 12.34
    url, payload = transport.requests[0]
    assert url.endswith("/getBalance")
    assert payload == {"clientKey": "test-key"}


def test_solve_funcaptcha_success_with_polling():
    client, transport = make_client(
        [
            {"errorId": 0, "taskId": "task-1"},
            {"errorId": 0, "status": "processing"},
            {"errorId": 0, "status": "processing"},
            {"errorId": 0, "status": "ready", "solution": {"token": "tok-abc"}},
        ]
    )
    token = asyncio.run(client.solve_funcaptcha("https://www.roblox.com/login"))
    assert token == "tok-abc"

    create_url, create_payload = transport.requests[0]
    assert create_url.endswith("/createTask")
    task = create_payload["task"]
    assert task["type"] == "FunCaptchaTaskProxyless"
    assert task["websiteURL"] == "https://www.roblox.com/login"
    assert task["websitePublicKey"] == ROBLOX_PUBLIC_KEY

    poll_url, poll_payload = transport.requests[1]
    assert poll_url.endswith("/getTaskResult")
    assert poll_payload["taskId"] == "task-1"


def test_solve_funcaptcha_forwards_subdomain_and_blob():
    client, transport = make_client(
        [
            {"errorId": 0, "taskId": "t"},
            {"errorId": 0, "status": "ready", "solution": {"token": "x"}},
        ]
    )
    asyncio.run(
        client.solve_funcaptcha(
            "https://www.roblox.com/login",
            subdomain="roblox-api.arkoselabs.com",
            blob_data="blob-bytes",
        )
    )
    task = transport.requests[0][1]["task"]
    assert task["funcaptchaApiJSSubdomain"] == "roblox-api.arkoselabs.com"
    assert "blob" in task["data"]


def test_api_error_raises_captcha_task_error():
    client, _ = make_client(
        [{"errorId": 1, "errorCode": "ERROR_KEY_DOES_NOT_EXIST", "errorDescription": "bad key"}]
    )
    with pytest.raises(CaptchaTaskError, match="ERROR_KEY_DOES_NOT_EXIST"):
        asyncio.run(client.balance())


def test_network_failure_raises_captcha_task_error():
    client, _ = make_client([ConnectionError("no network")])
    with pytest.raises(CaptchaTaskError, match="failed"):
        asyncio.run(client.balance())


def test_create_task_without_task_id_raises():
    client, _ = make_client([{"errorId": 0}])
    with pytest.raises(CaptchaTaskError, match="taskId"):
        asyncio.run(client.solve_funcaptcha("https://www.roblox.com/login"))


def test_ready_without_token_raises():
    client, _ = make_client(
        [
            {"errorId": 0, "taskId": "t"},
            {"errorId": 0, "status": "ready", "solution": {}},
        ]
    )
    with pytest.raises(CaptchaTaskError, match="token"):
        asyncio.run(client.solve_funcaptcha("https://www.roblox.com/login"))


def test_solve_times_out_when_never_ready():
    # One "processing" response; the sticky replay keeps it coming forever.
    client, _ = make_client(
        [{"errorId": 0, "taskId": "t"}, {"errorId": 0, "status": "processing"}],
        solve_timeout_s=0.05,
    )
    with pytest.raises(CaptchaTimeoutError):
        asyncio.run(client.solve_funcaptcha("https://www.roblox.com/login"))


def test_api_error_during_polling_raises():
    client, _ = make_client(
        [
            {"errorId": 0, "taskId": "t"},
            {"errorId": 1, "errorCode": "ERROR_TASK_NOT_FOUND", "errorDescription": "gone"},
        ]
    )
    with pytest.raises(CaptchaTaskError, match="ERROR_TASK_NOT_FOUND"):
        asyncio.run(client.solve_funcaptcha("https://www.roblox.com/login"))
