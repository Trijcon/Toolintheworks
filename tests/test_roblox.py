"""Tests for roblox.auth: login flow, authenticated check, state persistence."""

import asyncio

import pytest

from browser.session import Session
from fakes import FakeAPIResponse, FakeContext, FakeElement, make_browser_with_context
from roblox.auth import (
    AUTHENTICATED_API,
    DEFAULT_SELECTORS,
    LoginResult,
    is_logged_in,
    login,
    save_login_state,
)
from roblox.exceptions import InvalidCredentialsError, LoginBlockedError, LoginError


def make_session() -> tuple[Session, FakeContext]:
    _, context = make_browser_with_context()
    return Session(context, timeout_ms=5000), context


def test_is_logged_in_returns_result_on_200():
    session, context = make_session()
    context.request.response = FakeAPIResponse(200, {"id": 7, "name": "tester"})
    result = asyncio.run(is_logged_in(session))
    assert result == LoginResult(user_id=7, username="tester")
    assert context.request.calls == [AUTHENTICATED_API]


def test_is_logged_in_returns_none_when_unauthenticated():
    session, context = make_session()
    context.request.response = FakeAPIResponse(401, {"errors": [{"code": 0}]})
    assert asyncio.run(is_logged_in(session)) is None


def test_is_logged_in_returns_none_when_payload_has_no_id():
    session, context = make_session()
    context.request.response = FakeAPIResponse(200, {"unexpected": True})
    assert asyncio.run(is_logged_in(session)) is None


def test_login_success_flow():
    session, context = make_session()
    context.request.response = FakeAPIResponse(200, {"id": 42, "name": "player"})
    result = asyncio.run(login(session, "my_user", "secret", poll_interval_s=0.0))
    assert result == LoginResult(user_id=42, username="player")

    page = session.pages[0]
    assert page.goto_calls == [("https://www.roblox.com/login", "domcontentloaded")]
    assert page.fill_calls == [
        (DEFAULT_SELECTORS["username_input"], "my_user"),
        (DEFAULT_SELECTORS["password_input"], "secret"),
    ]
    assert page.click_calls == [DEFAULT_SELECTORS["submit_button"]]
    assert page.is_open  # the page stays open after login


def test_login_success_with_custom_selectors_and_existing_page():
    session, context = make_session()
    context.request.response = FakeAPIResponse(200, {"id": 1, "name": "a"})
    page = asyncio.run(session.new_page())
    result = asyncio.run(
        login(
            session,
            "u",
            "p",
            page=page,
            selectors={"username_input": "#user", "password_input": "#pass", "submit_button": "#go"},
            poll_interval_s=0.0,
        )
    )
    assert result.user_id == 1
    assert page.fill_calls == [("#user", "u"), ("#pass", "p")]
    assert page.click_calls == ["#go"]
    assert len(session.pages) == 1  # no extra page was created


def test_login_rejects_invalid_credentials():
    session, context = make_session()
    context.request.response = FakeAPIResponse(401)
    page = asyncio.run(session.new_page())
    page.elements[DEFAULT_SELECTORS["error_message"]] = FakeElement(
        "Incorrect username or password"
    )
    with pytest.raises(InvalidCredentialsError):
        asyncio.run(login(session, "u", "p", page=page, poll_interval_s=0.0))


def test_login_reports_captcha_challenge():
    session, context = make_session()
    context.request.response = FakeAPIResponse(401)
    page = asyncio.run(session.new_page())
    page.elements[DEFAULT_SELECTORS["captcha_challenge"]] = FakeElement()
    with pytest.raises(LoginBlockedError):
        asyncio.run(login(session, "u", "p", page=page, poll_interval_s=0.0))


def test_login_times_out_without_any_signal():
    session, context = make_session()
    context.request.response = FakeAPIResponse(401)
    with pytest.raises(LoginError):
        asyncio.run(login(session, "u", "p", timeout_ms=60, poll_interval_s=0.01))


def test_login_rejects_empty_credentials():
    session, _ = make_session()
    with pytest.raises(LoginError):
        asyncio.run(login(session, "", "p"))


def test_login_on_closed_session_raises():
    session, _ = make_session()
    asyncio.run(session.close())
    with pytest.raises(Exception, match="closed"):
        asyncio.run(login(session, "u", "p"))


def test_save_login_state_writes_to_path():
    session, context = make_session()
    state = asyncio.run(save_login_state(session, "saved.json"))
    assert state["cookies"]
    assert context.storage_state_paths == ["saved.json"]


def test_session_storage_state_passes_path():
    session, context = make_session()
    state = asyncio.run(session.storage_state(path="state.json"))
    assert state["cookies"]
    assert context.storage_state_paths == ["state.json"]
