"""Shared fixtures for the browser test suite."""

import pytest

from fakes import FakePlaywrightHandle


@pytest.fixture
def fake_playwright(monkeypatch) -> FakePlaywrightHandle:
    """Replace browser.manager's async_playwright with an in-memory fake."""
    handle = FakePlaywrightHandle()
    monkeypatch.setattr("browser.manager.async_playwright", lambda: handle)
    return handle
