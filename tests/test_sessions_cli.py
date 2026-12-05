"""Tests for `python -m fleet sessions`: the real command line and
lifecycle against a fake browser (the browser itself is exercised in
test_sessions_live.py)."""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from browser.exceptions import UnknownProfileError
from browser.profiles import ProfileStore
from fleet.__main__ import main
from fakes import FakePlaywrightHandle
from logger import _VERBOSE_PACKAGES

LOCAL = "http://127.0.0.1:8000/"


@pytest.fixture
def fake_playwright(monkeypatch) -> FakePlaywrightHandle:
    handle = FakePlaywrightHandle()
    monkeypatch.setattr("browser.manager.async_playwright", lambda: handle)
    return handle


@pytest.fixture(autouse=True)
def quiet_logging():
    """The CLI raises this project's loggers to INFO: put them back after."""
    import logging

    levels = {name: logging.getLogger(name).level for name in _VERBOSE_PACKAGES}
    yield
    for name, level in levels.items():
        logging.getLogger(name).setLevel(level)


@pytest.fixture
def root(tmp_path, monkeypatch) -> str:
    monkeypatch.delenv("TOOLINTHEWORKS_PROFILES", raising=False)
    return str(tmp_path / "profiles")


def run(*argv) -> int:
    return main(["sessions", *argv])


def saved(root, name):
    with ProfileStore(root) as store:
        return store.get(name)


def history(root, name):
    with ProfileStore(root) as store:
        return [(event["kind"], event["detail"]) for event in store.events(name)]


def context(fake_playwright, index=-1):
    return fake_playwright.playwright.chromium.persistent_contexts[index]


# --- profiles --------------------------------------------------------------------


def test_create_list_and_show(root, capsys):
    assert run("create", "tester", "--root", root, "--locale", "en-US",
               "--viewport", "1280x720",
               "--proxy", "http://user:secret@proxy.example:8080") == 0
    assert "created tester" in capsys.readouterr().out

    assert run("list", "--root", root) == 0
    out = capsys.readouterr().out
    assert "tester" in out and "never" in out           # never opened so far

    assert run("show", "tester", "--root", root) == 0
    out = capsys.readouterr().out
    assert "secret" not in out                          # proxy credentials stay out of output
    assert "http://proxy.example:8080" in out
    assert "launch options" in out and "create" in out and "history" in out


def test_bad_name_and_duplicate_are_rejected(root, capsys):
    assert run("create", "bad name", "--root", root) == 1
    assert "not usable as a directory name" in capsys.readouterr().err

    assert run("create", "tester", "--root", root) == 0
    assert run("create", "tester", "--root", root) == 1
    assert "already exists" in capsys.readouterr().err


def test_no_profiles_yet(root, capsys):
    assert run("list", "--root", root) == 0
    assert "no profiles" in capsys.readouterr().out


# --- opening ---------------------------------------------------------------------


def test_open_visits_records_and_closes(fake_playwright, root, capsys):
    run("create", "tester", "--root", root)
    capsys.readouterr()

    assert run("open", "tester", "--url", LOCAL, "--root", root) == 0

    page = context(fake_playwright).pages[0]
    assert page.goto_calls == [(LOCAL, "domcontentloaded")]
    assert page.clock.installs == []                    # real time
    assert page.is_open is False                        # the browser was closed again
    profile = saved(root, "tester")
    assert (profile.opens, profile.visits, profile.origins) == (1, 1, ["http://127.0.0.1:8000"])
    out = capsys.readouterr().out
    assert f'[sessions] tester: {LOCAL} - "Fake Page"' in out
    assert "ok (age 0s, renew after 7d)" in out
    assert "closed; state kept in" in out
    assert history(root, "tester") == [("create", ""), ("open", "visit")]


def test_open_with_an_age_installs_the_clock_and_reads_the_policy_at_that_moment(
        fake_playwright, root, capsys):
    run("create", "tester", "--test", "--root", root)
    capsys.readouterr()

    assert run("open", "tester", "--url", LOCAL, "--age", "30d", "--root", root) == 0

    started = saved(root, "tester").created_at
    assert context(fake_playwright).pages[0].clock.installs == [
        datetime.fromtimestamp(started, timezone.utc) + timedelta(days=30)]
    out = capsys.readouterr().out
    assert "simulated age 30d" in out
    assert "due for renewal (age 30d, renew after 7d)" in out


def test_simulated_time_is_refused_for_other_sites_before_any_launch(
        fake_playwright, root, capsys):
    run("create", "tester", "--root", root)
    capsys.readouterr()

    assert run("open", "tester", "--url", LOCAL, "--url", "https://example.com/",
               "--age", "1d", "--root", root) == 1

    err = capsys.readouterr().err
    assert "https://example.com/ is not a local address" in err
    assert "--authorized" in err                         # the way out is named
    assert fake_playwright.playwright.chromium.persistent_calls == []
    assert saved(root, "tester").opens == 0


def test_an_authorized_site_may_be_opened_with_a_clock(fake_playwright, root):
    run("create", "tester", "--test", "--root", root)

    assert run("open", "tester", "--url", "https://staging.example.com/",
               "--now", "2026-06-01T12:00:00", "--authorized", "--root", root) == 0
    assert context(fake_playwright).pages[0].clock.installs == [
        datetime(2026, 6, 1, 12, tzinfo=timezone.utc)]


def test_open_reports_what_the_page_says_and_the_errors_it_threw(
        fake_playwright, root, capsys, monkeypatch):
    run("create", "tester", "--root", root)
    capsys.readouterr()

    async def fake_visit(session, url):
        return {"url": url, "title": "Test site", "origin": "http://127.0.0.1:8000",
                "report": {"returning": True, "age_days": 30}, "cookies": [],
                "errors": ["TOKEN_DAYS is not defined"]}

    monkeypatch.setattr("fleet.sessions.visit", fake_visit)

    assert run("open", "tester", "--url", LOCAL, "--root", root) == 0
    out = capsys.readouterr().out
    assert "page says: returning=true age_days=30" in out
    assert "page error: TOKEN_DAYS is not defined" in out


def test_simulated_time_is_refused_for_a_live_profile(fake_playwright, root, capsys):
    """Test work and live sessions stay apart: a live profile never gets a
    simulated clock, even for a local address."""
    run("create", "tester", "--root", root)
    capsys.readouterr()

    assert run("open", "tester", "--url", LOCAL, "--age", "30d", "--root", root) == 1

    err = capsys.readouterr().err
    assert "limited to test profiles" in err and "--test" in err
    assert fake_playwright.playwright.chromium.persistent_calls == []   # nothing was launched
    assert saved(root, "tester").kind == "live"


def test_create_test_names_the_kind(root, capsys):
    assert run("create", "tester", "--test", "--root", root) == 0
    assert saved(root, "tester").kind == "test"
    assert run("list", "--root", root) == 0
    assert "test" in capsys.readouterr().out


def test_bad_duration_and_unknown_profile_exit_1(root, capsys):
    run("create", "tester", "--root", root)
    capsys.readouterr()

    assert run("open", "tester", "--url", LOCAL, "--age", "30", "--root", root) == 1
    assert "is not a duration" in capsys.readouterr().err

    assert run("open", "ghost", "--url", LOCAL, "--root", root) == 1
    assert "Unknown profile 'ghost'" in capsys.readouterr().err

    assert run("show", "ghost", "--root", root) == 1
    assert "Unknown profile 'ghost'" in capsys.readouterr().err


def test_a_failure_line_says_what_the_browser_reported(fake_playwright, root, capsys):
    run("create", "tester", "--root", root)
    capsys.readouterr()
    fake_playwright.playwright.chromium.launch_error = RuntimeError(
        "user data directory is already in use")

    assert run("open", "tester", "--url", LOCAL, "--root", root) == 1

    err = capsys.readouterr().err
    assert "Could not launch chromium" in err
    assert "user data directory is already in use" in err   # the cause, on the same line


# --- snapshots, restores, deletion -----------------------------------------------


def test_snapshot_then_restore_into_another_profile(fake_playwright, root, capsys):
    run("create", "tester", "--root", root)
    capsys.readouterr()
    state_file = Path(root).parent / "state.json"

    assert run("snapshot", "tester", "--out", str(state_file), "--root", root) == 0

    assert json.loads(state_file.read_text(encoding="utf-8"))["_toolintheworks"]["profile"] == "tester"
    out = capsys.readouterr().out
    assert "snapshot ->" in out and "treat it like a password" in out
    # a snapshot opens the browser on the profile: it is recorded as one
    assert history(root, "tester") == [
        ("create", ""), ("open", "snapshot"), ("snapshot", f"manual {state_file}")]

    run("create", "copy", "--root", root)
    capsys.readouterr()

    assert run("restore", "copy", "--state", str(state_file), "--age", "10d", "--root", root) == 0

    out = capsys.readouterr().out
    assert "restored from" in out and "10d" in out
    assert history(root, "copy")[1] == ("open", "restore")
    assert saved(root, "copy").created_at == saved(root, "tester").created_at   # the captured session's start


def test_delete_asks_first(root, capsys, monkeypatch):
    run("create", "tester", "--root", root)
    capsys.readouterr()

    monkeypatch.setattr("builtins.input", lambda prompt: "n")
    assert run("delete", "tester", "--root", root) == 0
    assert "cancelled" in capsys.readouterr().out
    assert Path(root, "tester").is_dir()

    assert run("delete", "tester", "--yes", "--root", root) == 0
    assert "deleted tester" in capsys.readouterr().out
    assert not Path(root, "tester").exists()
    with pytest.raises(UnknownProfileError):
        saved(root, "tester")


# --- the demo --------------------------------------------------------------------


def test_demo_runs_the_whole_lifecycle_in_a_temporary_directory(
        fake_playwright, monkeypatch, capsys, tmp_path):
    monkeypatch.chdir(tmp_path)                        # nothing may land in the working directory

    assert run("demo") == 0

    out = capsys.readouterr().out
    for step in ("1. First open", "2. Opened again", "3. Opened with a simulated age of 30d",
                 "4. Snapshot saved", "5. Restored into 'demo-copy'", "6. Restored with the cookies"):
        assert step in out
    opened = [path for path, _ in fake_playwright.playwright.chromium.persistent_calls]
    # 3 visits + 1 snapshot on 'demo'; 2 restores + 2 visits on 'demo-copy'
    assert len(opened) == 8
    assert not (tmp_path / "profiles").exists()
    assert not Path(opened[0]).is_relative_to(tmp_path)      # a temporary directory of its own


def test_demo_can_keep_its_profiles_for_inspection(fake_playwright, root, capsys):
    assert run("demo", "--keep", "--root", root) == 0
    assert "kept under" in capsys.readouterr().out
    assert saved(root, "demo").opens == 4 and saved(root, "demo-copy").opens == 4

    # a second run would have to delete them first: it says so instead
    assert run("demo", "--keep", "--root", root) == 1
    assert "Profile 'demo' already exists" in capsys.readouterr().err
