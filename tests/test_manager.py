"""Tests for BrowserManager: launch, session tracking, and cleanup."""

import asyncio

import pytest

from browser.exceptions import BrowserLaunchError, ContextClosedError, UnsupportedBrowserError
from browser.manager import BrowserManager


def test_unsupported_browser_type_raises_at_construction():
    with pytest.raises(UnsupportedBrowserError) as excinfo:
        BrowserManager(browser_type="safari")
    assert "safari" in str(excinfo.value)


def test_browser_type_is_normalized():
    assert BrowserManager(browser_type=" FIREFOX ").browser_type == "firefox"


def test_invalid_timeout_raises_at_construction():
    with pytest.raises(ValueError):
        BrowserManager(timeout_ms=0)
    with pytest.raises(ValueError):
        BrowserManager(timeout_ms=-1000)


def test_is_running_is_a_sync_property():
    assert isinstance(BrowserManager.is_running, property)
    assert BrowserManager().is_running is False


def test_start_launches_the_configured_browser_with_native_headless(fake_playwright):
    manager = BrowserManager(browser_type="chromium", headless=True)
    asyncio.run(manager.start())
    assert manager.is_running
    # No --headless=new, no --no-sandbox: only native keyword parameters.
    assert fake_playwright.playwright.chromium.launch_kwargs == [
        {"headless": True, "timeout": manager.timeout_ms}
    ]
    asyncio.run(manager.stop())


@pytest.mark.parametrize("browser_type", ["chromium", "firefox", "webkit"])
def test_all_supported_browser_types_launch(fake_playwright, browser_type):
    manager = BrowserManager(browser_type=browser_type)
    asyncio.run(manager.start())
    assert manager.is_running
    driver = getattr(fake_playwright.playwright, browser_type)
    assert len(driver.launched) == 1
    asyncio.run(manager.stop())


def test_launch_failure_raises_and_does_not_leak_playwright(fake_playwright):
    fake_playwright.playwright.chromium.launch_error = RuntimeError("boom")
    manager = BrowserManager()
    with pytest.raises(BrowserLaunchError) as excinfo:
        asyncio.run(manager.start())
    assert isinstance(excinfo.value.__cause__, RuntimeError)
    assert not manager.is_running
    # The Playwright instance started before the failure was shut down again.
    assert fake_playwright.playwright.stop_calls == 1


def test_start_is_idempotent(fake_playwright):
    manager = BrowserManager()
    asyncio.run(manager.start())
    asyncio.run(manager.start())
    assert len(fake_playwright.playwright.chromium.launched) == 1
    asyncio.run(manager.stop())


def test_stop_without_start_is_a_no_op(fake_playwright):
    manager = BrowserManager()
    asyncio.run(manager.stop())
    assert not manager.is_running
    assert fake_playwright.playwright.stop_calls == 0


def test_stop_closes_sessions_browser_and_playwright(fake_playwright):
    manager = BrowserManager()
    asyncio.run(manager.start())
    session = asyncio.run(manager.new_session())

    asyncio.run(manager.stop())

    assert session.is_closed
    browser = fake_playwright.playwright.chromium.launched[0]
    assert browser.close_calls == 1
    assert fake_playwright.playwright.stop_calls == 1
    assert not manager.is_running
    assert manager.sessions == []
    with pytest.raises(ContextClosedError):
        asyncio.run(manager.new_session())


def test_context_manager_starts_and_stops(fake_playwright):
    async def scenario():
        async with BrowserManager() as manager:
            assert manager.is_running
            return manager

    manager = asyncio.run(scenario())
    assert not manager.is_running
    assert fake_playwright.playwright.stop_calls == 1


def test_new_session_before_start_raises():
    manager = BrowserManager()
    with pytest.raises(ContextClosedError):
        asyncio.run(manager.new_session())


def test_each_session_gets_its_own_context_and_closes_only_it(fake_playwright):
    async def scenario():
        async with BrowserManager() as manager:
            session_a = await manager.new_session()
            session_b = await manager.new_session()
            page_a = await session_a.new_page()

            # Closing session A must not touch session B's context.
            await session_a.close()
            assert session_a.is_closed
            assert not session_b.is_closed
            page_b = await session_b.new_page()
            assert page_a.context is not page_b.context
            return session_b

    session_b = asyncio.run(scenario())
    # Manager shutdown closed the remaining session's context too.
    assert session_b.is_closed


def test_new_session_forwards_context_kwargs(fake_playwright):
    async def scenario():
        async with BrowserManager() as manager:
            return await manager.new_session(storage_state="state.json")

    session = asyncio.run(scenario())
    assert session.context.init_kwargs == {"storage_state": "state.json"}


def test_manager_still_shuts_down_after_session_errors(fake_playwright):
    async def scenario():
        async with BrowserManager() as manager:
            session = await manager.new_session()
            # Simulate a failing operation on the session.
            try:
                await session.navigate("not-a-url")
            except Exception:
                pass
            return manager

    manager = asyncio.run(scenario())
    assert not manager.is_running
    assert fake_playwright.playwright.stop_calls == 1


# -- persistent profiles: a browser that keeps its directory ---------------------


def test_persistent_session_launches_its_own_browser_on_the_profile(fake_playwright, tmp_path):
    profile_dir = str(tmp_path / "profile")
    viewport = {"width": 1280, "height": 720}

    async def scenario():
        manager = BrowserManager(headless=True)
        session = await manager.persistent_session(
            profile_dir, locale="en-US", viewport=viewport)
        first_page = session.pages[0]
        await manager.stop()
        return manager, session, first_page

    manager, session, first_page = asyncio.run(scenario())
    assert fake_playwright.playwright.chromium.persistent_calls == [
        (profile_dir, {"headless": True, "timeout": manager.timeout_ms,
                       "locale": "en-US", "viewport": viewport})
    ]
    # no shared browser is launched just for a profile
    assert fake_playwright.playwright.chromium.launch_kwargs == []
    # the context's own page is the session's first page, with the timeout set
    assert first_page.context is session.context
    assert first_page.default_navigation_timeout == manager.timeout_ms
    assert session.is_closed
    assert manager.sessions == []
    assert fake_playwright.playwright.stop_calls == 1


def test_a_manager_for_profiles_only_starts_no_shared_browser(fake_playwright, tmp_path):
    async def scenario():
        async with BrowserManager(shared=False) as manager:
            assert not manager.is_running
            return await manager.persistent_session(str(tmp_path / "p"))

    session = asyncio.run(scenario())
    assert fake_playwright.playwright.chromium.launch_kwargs == []
    assert session.is_closed
    assert fake_playwright.playwright.stop_calls == 1


def test_persistent_launch_failure_names_the_profile_and_leaks_nothing(fake_playwright, tmp_path):
    fake_playwright.playwright.chromium.launch_error = RuntimeError("profile is in use")

    with pytest.raises(BrowserLaunchError) as excinfo:
        asyncio.run(BrowserManager().persistent_session(str(tmp_path / "busy")))

    assert str(tmp_path / "busy") in str(excinfo.value)
    assert isinstance(excinfo.value.__cause__, RuntimeError)
    # the Playwright it started is shut down again
    assert fake_playwright.playwright.stop_calls == 1


def test_persistent_session_needs_a_directory():
    with pytest.raises(ValueError):
        asyncio.run(BrowserManager().persistent_session(""))
