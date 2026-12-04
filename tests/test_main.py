"""Tests for the main.py CLI: commands, flows, shutdown, and no signup code."""

import pytest

import main
from fakes import FakeAPIResponse, FakePlaywrightHandle


@pytest.fixture
def fake_playwright(monkeypatch) -> FakePlaywrightHandle:
    handle = FakePlaywrightHandle()
    monkeypatch.setattr("browser.manager.async_playwright", lambda: handle)
    return handle


@pytest.fixture(autouse=True)
def clean_credentials_env(monkeypatch):
    for key in ("ROBLOX_USERNAME", "ROBLOX_EMAIL", "ROBLOX_PASSWORD"):
        monkeypatch.delenv(key, raising=False)


def test_flows_exist_and_signup_automation_is_removed():
    assert callable(main.test_flow)
    assert callable(main.browser_flow)
    assert callable(main.login_flow)  # login is a supported command
    assert callable(main.main)
    for removed in ("create_account", "signup_flow"):  # no signup automation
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


def test_login_command_without_credentials_exits_1(fake_playwright):
    assert main.main(["login"]) == 1
    # It must fail before any browser is launched.
    assert fake_playwright.playwright.chromium.launched == []


def test_login_command_fresh_login_saves_state(fake_playwright, monkeypatch, tmp_path):
    monkeypatch.setenv("ROBLOX_USERNAME", "tester")
    monkeypatch.setenv("ROBLOX_PASSWORD", "secret")
    state_path = tmp_path / "state.json"
    monkeypatch.setattr(main, "DEFAULT_STATE_PATH", str(state_path))
    # First authenticated check: 401 (fresh). After submit: 200 (logged in).
    fake_playwright.playwright.chromium.default_api_response = [
        FakeAPIResponse(401),
        FakeAPIResponse(200, {"id": 9, "name": "tester"}),
    ]

    exit_code = main.main(["login"])

    assert exit_code == 0
    browser = fake_playwright.playwright.chromium.launched[0]
    context = browser.contexts[0]
    page = context.pages[0]
    assert ("#login-username", "tester") in page.fill_calls
    # No submit button element was seeded in the fake, so the flow used the
    # Enter fallback - exactly the path a real A/B rendering can force.
    assert ("#login-password", "Enter") in page.press_calls
    assert context.storage_state_paths == [str(state_path)]
    assert fake_playwright.playwright.stop_calls == 1


def test_login_command_resumes_saved_session(fake_playwright, monkeypatch, tmp_path):
    monkeypatch.setenv("ROBLOX_USERNAME", "tester")
    monkeypatch.setenv("ROBLOX_PASSWORD", "secret")
    state_path = tmp_path / "state.json"
    monkeypatch.setattr(main, "DEFAULT_STATE_PATH", str(state_path))
    fake_playwright.playwright.chromium.default_api_response = FakeAPIResponse(
        200, {"id": 9, "name": "tester"}
    )

    exit_code = main.main(["login"])

    assert exit_code == 0
    context = fake_playwright.playwright.chromium.launched[0].contexts[0]
    # The saved cookies already authenticate: no page, no form, state re-saved.
    assert context.pages == []
    assert context.storage_state_paths == [str(state_path)]
