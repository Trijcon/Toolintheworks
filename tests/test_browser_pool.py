"""Tests for the shared browser pool (fakes - no real browser)."""

import asyncio
import pytest

from browser.session import Session
from fleet.browser_pool import BrowserPool
from fakes import FakePlaywrightHandle


@pytest.fixture
def fake_pw(monkeypatch) -> FakePlaywrightHandle:
    handle = FakePlaywrightHandle()
    monkeypatch.setattr("browser.manager.async_playwright", lambda: handle)
    return handle


def make_pool(fake_pw, size=2):
    from browser.manager import BrowserManager

    manager = BrowserManager(headless=True, timeout_ms=30000)
    return BrowserPool(manager, size=size)


def test_pool_size_must_be_positive(fake_pw):
    with pytest.raises(ValueError):
        make_pool(fake_pw, size=0)


def test_pool_warms_sessions_and_lends_them(fake_pw):
    pool = make_pool(fake_pw, size=2)

    async def run():
        await pool.start()
        assert pool.stats() == {"total": 2, "idle": 2}
        async with pool.session() as s1:
            assert pool.stats()["idle"] == 1
            async with pool.session() as s2:
                assert s1 is not s2
        assert pool.stats()["idle"] == 2
        await pool.aclose()

    asyncio.run(run())
    assert fake_pw.playwright.chromium.launched[0].contexts and True


def test_sessions_return_on_handler_exception(fake_pw):
    pool = make_pool(fake_pw, size=1)

    async def run():
        await pool.start()
        with pytest.raises(RuntimeError):
            async with pool.session() as s:
                raise RuntimeError("handler blew up")
        assert pool.stats()["idle"] == 1  # session still returned
        await pool.aclose()

    asyncio.run(run())


def test_broken_session_replaced_on_acquire(fake_pw):
    pool = make_pool(fake_pw, size=1)

    async def run():
        await pool.start()
        # break the pooled session (browser crashed)
        pool._sessions[0].context.closed = True
        async with pool.session() as s:
            assert not s.is_closed  # a fresh session replaced it
        assert pool.stats()["total"] == 1
        await pool.aclose()

    asyncio.run(run())


def test_aclose_shuts_browser_down(fake_pw):
    pool = make_pool(fake_pw, size=1)

    async def run():
        await pool.start()
        assert len(fake_pw.playwright.chromium.launched) == 1
        await pool.aclose()
        assert pool.stats() == {"total": 0, "idle": 0}
        assert not fake_pw.playwright.chromium.launched[0].is_connected()

    asyncio.run(run())


def test_acquire_timeout_when_pool_exhausted(fake_pw):
    pool = make_pool(fake_pw, size=1)

    async def run():
        await pool.start()
        async with pool.session():
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(
                    pool.session(timeout_s=0.2).__aenter__(), timeout=5
                )
        await pool.aclose()

    asyncio.run(run())
