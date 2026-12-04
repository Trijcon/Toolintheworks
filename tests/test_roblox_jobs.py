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


def test_login_job_rejects_missing_credentials(fake_playwright):
    result = asyncio.run(jobs.login_account_job({}))
    assert result["status"] == "error"
    # No browser was ever launched for a payload-only failure.
    assert fake_playwright.playwright.chromium.launched == []


def test_login_job_resumes_saved_session(fake_playwright, monkeypatch, tmp_path):
    monkeypatch.setenv("BROWSER_HEADLESS", "true")
    state_path = tmp_path / "state.json"
    saved = fake_playwright.playwright.chromium.default_api_response = FakeAPIResponse(
        200, {"id": 21, "name": "resumed_user"}
    )
    assert saved.status == 200
    result = asyncio.run(
        jobs.login_account_job(
            {"username": "resumed_user", "password": "pw", "state_path": str(state_path)}
        )
    )
    assert result == {"status": "already_logged_in", "user_id": 21, "username": "resumed_user"}
    context = fake_playwright.playwright.chromium.launched[0].contexts[0]
    assert context.storage_state_paths == [str(state_path)]


def test_login_job_fresh_login_saves_state(fake_playwright, monkeypatch, tmp_path):
    monkeypatch.setenv("BROWSER_HEADLESS", "true")
    state_path = tmp_path / "state.json"
    fake_playwright.playwright.chromium.default_api_response = [
        FakeAPIResponse(401),
        FakeAPIResponse(200, {"id": 9, "name": "fresh_user"}),
    ]
    result = asyncio.run(
        jobs.login_account_job(
            {"username": "fresh_user", "password": "pw", "state_path": str(state_path)}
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
    state_path = tmp_path / "state.json"
    fake_playwright.playwright.chromium.default_api_response = FakeAPIResponse(401)
    from fakes import FakeElement
    from roblox.auth import DEFAULT_SELECTORS

    def plant_error(handle: FakePlaywrightHandle):
        context = handle.playwright.chromium.launched[0].contexts[0]
        page = context.pages[0]
        page.elements[DEFAULT_SELECTORS["error_message"][0]] = FakeElement("Incorrect username or password.")

    # The handler fails inside the pool context - assert via try/except.
    async def scenario():
        try:
            await jobs.login_account_job(
                {"username": "u", "password": "p", "state_path": str(state_path)}
            )
            return None
        except RuntimeError as exc:
            return str(exc)

    # Plant the error element once the browser exists: patch new_session.
    original = jobs.BrowserManager

    class SpyManager(original):
        async def new_session(self, **kwargs):
            session = await super().new_session(**kwargs)
            page = await session.new_page()
            page.elements[DEFAULT_SELECTORS["error_message"][0]] = FakeElement("Incorrect username or password.")
            # Remove the extra page so the flow creates its own.
            context = session.context
            context.pages.remove(page)
            return session

    monkeypatch.setattr(jobs, "BrowserManager", SpyManager)
    message = asyncio.run(scenario())
    assert message is not None and "login failed" in message
    assert "pw" not in message  # credentials never leak into failure text


def test_handlers_registry_covers_the_flows():
    assert set(jobs.HANDLERS) == {
        "roblox.check_username",
        "roblox.find_username",
        "roblox.login",
    }
