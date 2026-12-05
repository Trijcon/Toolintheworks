"""Tests for Session: context ownership, multi-page, navigation, cleanup."""

import asyncio

import pytest
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from browser.exceptions import (
    ContextClosedError,
    InvalidURLError,
    NavigationError,
    NavigationTimeoutError,
)
from browser.session import Session
from fakes import FakeContext, FakePage, make_browser_with_context


def make_session(timeout_ms: int = 5000) -> tuple[Session, FakeContext]:
    _, context = make_browser_with_context()
    return Session(context, timeout_ms=timeout_ms), context


def test_new_page_applies_configured_navigation_timeout():
    session, _ = make_session(timeout_ms=5000)
    page = asyncio.run(session.new_page())
    assert page.default_navigation_timeout == 5000


def test_multiple_pages_share_the_session_context():
    session, context = make_session()
    first = asyncio.run(session.new_page())
    second = asyncio.run(session.new_page())
    assert len(session.pages) == 2
    assert first.context is second.context is context


def test_new_page_after_close_raises():
    session, _ = make_session()
    asyncio.run(session.close())
    with pytest.raises(ContextClosedError):
        asyncio.run(session.new_page())


def test_navigate_creates_page_keeps_it_open_and_returns_it():
    session, _ = make_session()
    page = asyncio.run(session.navigate("https://example.com/"))
    assert page.url == "https://example.com/"
    assert page.is_open  # navigation must not close the page
    assert page in session.pages


def test_navigate_defaults_to_domcontentloaded():
    session, _ = make_session()
    page = asyncio.run(session.navigate("https://example.com/"))
    assert page.goto_calls == [("https://example.com/", "domcontentloaded")]


def test_navigate_can_reuse_an_existing_page():
    session, _ = make_session()
    existing = asyncio.run(session.new_page())
    returned = asyncio.run(session.navigate("https://example.com/", page=existing))
    assert returned is existing
    assert len(session.pages) == 1


def test_invalid_url_raises_before_any_page_is_created():
    session, _ = make_session()
    for bad_url in ("not-a-url", "ftp://example.com/file", "javascript:alert(1)", ""):
        with pytest.raises(InvalidURLError):
            asyncio.run(session.navigate(bad_url))
    assert len(session.pages) == 0


def test_navigation_timeout_raises_custom_error_and_preserves_cause():
    session, _ = make_session()
    page = asyncio.run(session.new_page())
    original = PlaywrightTimeoutError("Timeout 5000ms exceeded")
    page.goto_error = original
    with pytest.raises(NavigationTimeoutError) as excinfo:
        asyncio.run(session.navigate("https://example.com/", page=page))
    assert excinfo.value.__cause__ is original
    assert page.is_open  # page still usable after a timeout


def test_navigation_failure_raises_navigation_error_and_preserves_cause():
    session, _ = make_session()
    page = asyncio.run(session.new_page())
    original = PlaywrightError("net::ERR_NAME_NOT_RESOLVED")
    page.goto_error = original
    with pytest.raises(NavigationError) as excinfo:
        asyncio.run(session.navigate("https://example.com/", page=page))
    assert excinfo.value.__cause__ is original
    # Timeout errors must NOT be masked as generic navigation failures.
    assert not isinstance(excinfo.value, NavigationTimeoutError)


def test_close_is_idempotent():
    session, context = make_session()
    asyncio.run(session.close())
    asyncio.run(session.close())
    assert context.close_calls == 1


def test_close_closes_only_the_session_context():
    from fakes import FakeBrowser

    browser = FakeBrowser(None, headless=True)
    context_a = FakeContext(browser)
    context_b = FakeContext(browser)
    browser.contexts.extend([context_a, context_b])
    session_a = Session(context_a, timeout_ms=5000)

    asyncio.run(session_a.close())

    assert context_a.closed
    assert not context_b.closed


def test_externally_closed_context_is_detected():
    session, context = make_session()
    context.closed = True  # closed outside the session, e.g. browser teardown
    assert session.is_closed
    with pytest.raises(ContextClosedError):
        asyncio.run(session.new_page())


def test_navigation_into_externally_closed_context_raises_context_closed():
    session, context = make_session()
    page = asyncio.run(session.new_page())
    context.closed = True  # closed after the page was created
    with pytest.raises(ContextClosedError):
        asyncio.run(session.navigate("https://example.com/", page=page))


def test_invalid_session_timeout_raises():
    with pytest.raises(ValueError):
        Session(FakeContext(None), timeout_ms=-1)


def test_adopt_tracks_a_page_the_context_started_with():
    session, context = make_session(timeout_ms=5000)
    existing = FakePage(context)
    context.pages.append(existing)

    session.adopt(existing)
    session.adopt(existing)                 # twice: still tracked once

    assert session.pages == (existing,)
    assert existing.default_navigation_timeout == 5000


def test_adopt_after_close_is_refused():
    session, context = make_session()
    asyncio.run(session.close())

    with pytest.raises(ContextClosedError):
        session.adopt(FakePage(context))
