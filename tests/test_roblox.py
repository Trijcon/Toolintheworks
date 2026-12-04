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
    page = asyncio.run(session.new_page())
    # Seed the submit button so the click path (not the Enter fallback) runs.
    first_submit = DEFAULT_SELECTORS["submit_button"][0]
    page.elements[first_submit] = FakeElement()
    result = asyncio.run(
        login(session, "my_user", "secret", page=page, poll_interval_s=0.0)
    )
    assert result == LoginResult(user_id=42, username="player")

    assert page.goto_calls == [("https://www.roblox.com/login", "domcontentloaded")]
    assert page.fill_calls == [
        (DEFAULT_SELECTORS["username_input"], "my_user"),
        (DEFAULT_SELECTORS["password_input"], "secret"),
    ]
    assert page.elements[first_submit].clicked is True
    assert page.press_calls == []  # no Enter fallback needed
    assert page.is_open  # the page stays open after login


def test_login_submits_via_enter_when_no_button_matches():
    session, context = make_session()
    context.request.response = FakeAPIResponse(200, {"id": 1, "name": "a"})
    asyncio.run(login(session, "u", "p", poll_interval_s=0.0))
    page = session.pages[0]
    assert page.press_calls == [(DEFAULT_SELECTORS["password_input"], "Enter")]
    assert all(not el.clicked for el in page.elements.values())


def test_login_error_elements_with_empty_text_are_not_errors():
    # The alert elements exist even without an error; only text counts.
    session, context = make_session()
    context.request.response = FakeAPIResponse(401)
    page = asyncio.run(session.new_page())
    page.elements[DEFAULT_SELECTORS["error_message"][0]] = FakeElement("")  # empty
    with pytest.raises(LoginError):  # keeps polling until timeout
        asyncio.run(login(session, "u", "p", timeout_ms=60, poll_interval_s=0.01))


def test_login_success_with_custom_selectors_and_existing_page():
    session, context = make_session()
    context.request.response = FakeAPIResponse(200, {"id": 1, "name": "a"})
    page = asyncio.run(session.new_page())
    page.elements["#go"] = FakeElement()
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
    assert page.elements["#go"].clicked is True
    assert len(session.pages) == 1  # no extra page was created


def test_login_rejects_invalid_credentials():
    session, context = make_session()
    context.request.response = FakeAPIResponse(401)
    page = asyncio.run(session.new_page())
    page.elements[DEFAULT_SELECTORS["error_message"][0]] = FakeElement(
        "Incorrect username or password."
    )
    with pytest.raises(InvalidCredentialsError) as excinfo:
        asyncio.run(login(session, "u", "p", page=page, poll_interval_s=0.0))
    assert "Incorrect username or password." in str(excinfo.value)


def test_login_reports_captcha_challenge():
    session, context = make_session()
    context.request.response = FakeAPIResponse(401)
    page = asyncio.run(session.new_page())
    page.elements[DEFAULT_SELECTORS["captcha_challenge"][0]] = FakeElement()
    with pytest.raises(LoginBlockedError):
        asyncio.run(login(session, "u", "p", page=page, poll_interval_s=0.0))


def test_login_solves_and_delivers_captcha_then_succeeds():
    session, context = make_session()
    # First authenticated check: 401. After the token is delivered: 200.
    context.request.script = [FakeAPIResponse(401), FakeAPIResponse(200, {"id": 3, "name": "c"})]
    page = asyncio.run(session.new_page())
    page.elements[DEFAULT_SELECTORS["captcha_challenge"][0]] = FakeElement()
    page.evaluate_return = "callback"  # the page accepted the token
    solved = {"called": 0}

    async def provider() -> str:
        solved["called"] += 1
        return "tok-123"

    result = asyncio.run(
        login(session, "u", "p", page=page, poll_interval_s=0.0, captcha_token_provider=provider)
    )
    assert result.user_id == 3
    assert solved["called"] == 1
    assert page.evaluate_calls, "token delivery must run on the page"
    assert page.evaluate_calls[0][1] == "tok-123"


def test_login_captcha_token_without_delivery_point_raises():
    session, context = make_session()
    context.request.response = FakeAPIResponse(401)
    page = asyncio.run(session.new_page())
    page.elements[DEFAULT_SELECTORS["captcha_challenge"][0]] = FakeElement()
    page.evaluate_return = None  # no delivery point found on the page

    async def provider() -> str:
        return "tok-123"

    with pytest.raises(LoginBlockedError, match="no known token delivery point"):
        asyncio.run(
            login(session, "u", "p", page=page, poll_interval_s=0.0, captcha_token_provider=provider)
        )


def test_login_captcha_challenge_reappearing_raises():
    session, context = make_session()
    context.request.response = FakeAPIResponse(401)
    page = asyncio.run(session.new_page())
    page.elements[DEFAULT_SELECTORS["captcha_challenge"][0]] = FakeElement()
    page.evaluate_return = "input"  # delivered, but the challenge stays up

    async def provider() -> str:
        return "tok-123"

    with pytest.raises(LoginBlockedError, match="reappeared"):
        asyncio.run(
            login(session, "u", "p", page=page, poll_interval_s=0.0, captcha_token_provider=provider)
        )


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
