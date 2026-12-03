"""Tests for the main.py CLI: commands, flows, shutdown, and no signup code."""

import pytest

import main
from fakes import FakePlaywrightHandle


@pytest.fixture
def fake_playwright(monkeypatch) -> FakePlaywrightHandle:
    handle = FakePlaywrightHandle()
    monkeypatch.setattr("browser.manager.async_playwright", lambda: handle)
    return handle


def test_flows_exist_and_signup_automation_is_removed():
    assert callable(main.test_flow)
    assert callable(main.browser_flow)
    assert callable(main.main)
    for removed in ("create_account", "login"):
        assert not hasattr(main, removed)


def test_test_command_prints_url_and_shuts_down(fake_playwright, capsys):
    exit_code = main.main(["test"])
    assert exit_code == 0
    assert "https://www.roblox.com/" in capsys.readouterr().out
    assert fake_playwright.playwright.stop_calls == 1
    # test honors BROWSER_HEADLESS from config (default: false -> visible).
    assert fake_playwright.playwright.chromium.launched[0].headless is False


def test_browser_command_runs_headful_and_shuts_down_on_ctrl_c(fake_playwright, monkeypatch):
    class FakeEvent:
        async def wait(self):
            raise KeyboardInterrupt  # simulate the user pressing Ctrl+C

    monkeypatch.setattr(main.asyncio, "Event", FakeEvent)
    exit_code = main.main(["browser"])
    assert exit_code == 130
    assert fake_playwright.playwright.stop_calls == 1
    # The interactive command always opens a visible window.
    assert fake_playwright.playwright.chromium.launched[0].headless is False


def test_launch_failure_returns_exit_code_1(fake_playwright, capsys):
    fake_playwright.playwright.chromium.launch_error = RuntimeError("boom")
    assert main.main(["test"]) == 1


def test_unknown_command_exits_with_argparse_error():
    with pytest.raises(SystemExit):
        main.main(["signup"])  # no such command anymore
