"""Tests for Roblox flows as fleet job handlers."""

import asyncio

import pytest

import roblox.jobs as jobs
from fakes import FakeAPIResponse, FakePlaywrightHandle


class FakeTransport:
    def __init__(self, responses):
        self.queue = list(responses)
        self.last: dict | None = None
        self.requests: list[str] = []

    async def get_json(self, url: str) -> dict:
        self.requests.append(url)
        item = self.queue.pop(0) if self.queue else self.last
        if isinstance(item, Exception):
            raise item
        self.last = item
        return item


def test_check_username_job_reports_unusable(monkeypatch):
    transport = FakeTransport([{"code": 1, "message": "Username is already in use"}])
    _real = jobs.UsernameValidator
    monkeypatch.setattr(jobs, "UsernameValidator", lambda: _real(transport=transport))
    result = asyncio.run(jobs.check_username_job({"username": "Builderman"}))
    assert result == {
        "username": "Builderman",
        "code": 1,
        "message": "Username is already in use",
        "usable": False,
    }


def test_check_username_job_reports_usable(monkeypatch):
    transport = FakeTransport([{"code": 0, "message": "Username is valid"}])
    _real = jobs.UsernameValidator
    monkeypatch.setattr(jobs, "UsernameValidator", lambda: _real(transport=transport))
    result = asyncio.run(jobs.check_username_job({"username": "freename99"}))
    assert result["usable"] is True
    assert result["code"] == 0


def test_check_username_job_without_username_is_a_soft_failure():
    result = asyncio.run(jobs.check_username_job({}))
    assert result["usable"] is False
    assert "username" in result["error"]


def test_find_username_job_returns_a_name(monkeypatch):
    transport = FakeTransport([{"code": 1, "message": "in use"}, {"code": 0, "message": "valid"}])
    _real = jobs.UsernameValidator
    monkeypatch.setattr(jobs, "UsernameValidator", lambda: _real(transport=transport))
    result = asyncio.run(jobs.find_username_job({"max_attempts": 5}))
    assert result["usable"] is True
    assert result["username"]


def test_login_job_rejects_raw_password_in_payload(fake_playwright):
    """Fleet payloads are persisted in the ledger - raw passwords are
    refused outright; use credential_ref with env credentials."""
    result = asyncio.run(
        jobs.login_account_job({"username": "u", "password": "raw_secret", "credential_ref": "default"})
    )
    assert result["status"] == "error"
    assert "credential_ref" in result["error"]
    # No browser was launched for a rejected payload.
    assert fake_playwright.playwright.chromium.launched == []


def test_login_job_defaults_state_path_per_username(fake_playwright, monkeypatch, tmp_path):
    """Concurrent login jobs must not share one state file."""
    monkeypatch.setenv("BROWSER_HEADLESS", "true")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ROBLOX_USERNAME", "user_a")
    monkeypatch.setenv("ROBLOX_PASSWORD", "pw_a")
    fake_playwright.playwright.chromium.default_api_response = [
        FakeAPIResponse(401),
        FakeAPIResponse(200, {"id": 5, "name": "user_a"}),
    ]
    result = asyncio.run(jobs.login_account_job({"credential_ref": "default"}))
    assert result["status"] == "logged_in"
    context = fake_playwright.playwright.chromium.launched[0].contexts[0]
    assert context.storage_state_paths == ["states/user_a.json"]


def test_login_job_rejects_missing_credentials(fake_playwright):
    result = asyncio.run(jobs.login_account_job({}))
    assert result["status"] == "error"
    # No browser was ever launched for a payload-only failure.
    assert fake_playwright.playwright.chromium.launched == []


def test_login_job_resumes_saved_session(fake_playwright, monkeypatch, tmp_path):
    monkeypatch.setenv("BROWSER_HEADLESS", "true")
    monkeypatch.setenv("ROBLOX_USERNAME", "resumed_user")
    monkeypatch.setenv("ROBLOX_PASSWORD", "pw")
    state_path = tmp_path / "state.json"
    saved = fake_playwright.playwright.chromium.default_api_response = FakeAPIResponse(
        200, {"id": 21, "name": "resumed_user"}
    )
    assert saved.status == 200
    result = asyncio.run(
        jobs.login_account_job(
            {"credential_ref": "default", "state_path": str(state_path)}
        )
    )
    assert result == {"status": "already_logged_in", "user_id": 21, "username": "resumed_user"}
    context = fake_playwright.playwright.chromium.launched[0].contexts[0]
    assert context.storage_state_paths == [str(state_path)]


def test_login_job_credential_ref_resolves_from_env(fake_playwright, monkeypatch, tmp_path):
    """credential_ref='default' resolves credentials from the environment -
    secrets never travel inside job payloads."""
    import json as _json

    monkeypatch.setenv("BROWSER_HEADLESS", "true")
    monkeypatch.setenv("ROBLOX_USERNAME", "env_user")
    monkeypatch.setenv("ROBLOX_PASSWORD", "env_secret")
    state_path = tmp_path / "state.json"
    fake_playwright.playwright.chromium.default_api_response = [
        FakeAPIResponse(401),
        FakeAPIResponse(200, {"id": 33, "name": "env_user"}),
    ]
    result = asyncio.run(
        jobs.login_account_job({"credential_ref": "default", "state_path": str(state_path)})
    )
    assert result == {"status": "logged_in", "user_id": 33, "username": "env_user"}
    page = fake_playwright.playwright.chromium.launched[0].contexts[0].pages[0]
    assert ("#login-username", "env_user") in page.fill_calls
    assert ("#login-password", "env_secret") in page.fill_calls
    # credentials never appear in the result dict
    assert "env_secret" not in _json.dumps(result)


def test_login_job_unknown_credential_ref_errors(fake_playwright):
    result = asyncio.run(jobs.login_account_job({"credential_ref": "nonexistent"}))
    assert result["status"] == "error"
    assert "credential_ref" in result["error"]


def test_login_job_fresh_login_saves_state(fake_playwright, monkeypatch, tmp_path):
    monkeypatch.setenv("BROWSER_HEADLESS", "true")
    monkeypatch.setenv("ROBLOX_USERNAME", "fresh_user")
    monkeypatch.setenv("ROBLOX_PASSWORD", "pw")
    state_path = tmp_path / "state.json"
    fake_playwright.playwright.chromium.default_api_response = [
        FakeAPIResponse(401),
        FakeAPIResponse(200, {"id": 9, "name": "fresh_user"}),
    ]
    result = asyncio.run(
        jobs.login_account_job(
            {"credential_ref": "default", "state_path": str(state_path)}
        )
    )
    assert result == {"status": "logged_in", "user_id": 9, "username": "fresh_user"}
    context = fake_playwright.playwright.chromium.launched[0].contexts[0]
    page = context.pages[0]
    assert ("#login-username", "fresh_user") in page.fill_calls
    # Password never appears in the result.
    assert "password" not in result


def test_login_job_wraps_login_error_without_credentials_in_message(fake_playwright, monkeypatch, tmp_path):
    monkeypatch.setenv("BROWSER_HEADLESS", "true")
    monkeypatch.setenv("ROBLOX_USERNAME", "u")
    monkeypatch.setenv("ROBLOX_PASSWORD", "env_secret_pw")
    state_path = tmp_path / "state.json"
    fake_playwright.playwright.chromium.default_api_response = FakeAPIResponse(401)
    from fakes import FakeElement
    from roblox.auth import DEFAULT_SELECTORS

    # The handler fails inside the pool context - assert via try/except.
    async def scenario():
        try:
            await jobs.login_account_job(
                {"credential_ref": "default", "state_path": str(state_path)}
            )
            return None
        except RuntimeError as exc:
            return str(exc)


def test_login_job_wraps_login_error_without_credentials_in_message(fake_playwright, monkeypatch, tmp_path):
    monkeypatch.setenv("BROWSER_HEADLESS", "true")
    monkeypatch.setenv("ROBLOX_USERNAME", "u")
    monkeypatch.setenv("ROBLOX_PASSWORD", "env_secret_pw")
    state_path = tmp_path / "state.json"
    fake_playwright.playwright.chromium.default_api_response = FakeAPIResponse(401)
    from fakes import FakeElement
    from roblox.auth import DEFAULT_SELECTORS

    async def scenario():
        try:
            await jobs.login_account_job(
                {"credential_ref": "default", "state_path": str(state_path)}
            )
            return None
        except RuntimeError as exc:
            return str(exc)

    message = asyncio.run(scenario())
    assert message is not None and "login failed" in message
    assert "env_secret" not in message  # environment credentials never leak
    assert "pw" not in message.replace("https://", "")  # single-char check is unreliable; use exact secret


def test_handlers_registry_covers_the_flows():
    assert set(jobs.HANDLERS) == {
        "roblox.check_username",
        "roblox.find_username",
        "roblox.login",
    }
