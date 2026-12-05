"""Tests for the page clock: parsing, and its test-environment scope."""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from browser.clock import PageClock, format_duration, is_local, parse_duration, parse_moment
from browser.exceptions import BrowserError, ClockNotAuthorizedError
from fakes import FakeContext, FakePage

CREATED = datetime(2026, 1, 1, 12, tzinfo=timezone.utc).timestamp()
UTC = timezone.utc


@pytest.mark.parametrize("text, expected", [
    ("30d", timedelta(days=30)),
    ("12h", timedelta(hours=12)),
    ("45m", timedelta(minutes=45)),
    ("90s", timedelta(seconds=90)),
    ("1.5d", timedelta(hours=36)),
    (" 7D ", timedelta(days=7)),
])
def test_parse_duration(text, expected):
    assert parse_duration(text) == expected


@pytest.mark.parametrize("text", ["30", "d", "-5d", "1y", "", "30 days"])
def test_duration_needs_a_number_and_a_unit(text):
    with pytest.raises(ValueError):
        parse_duration(text)


@pytest.mark.parametrize("delta, expected", [
    (timedelta(days=30), "30d"),
    (timedelta(days=1, hours=2), "1d 2h"),
    (timedelta(minutes=5, seconds=3), "5m 3s"),
    (timedelta(seconds=45), "45s"),
    (timedelta(0), "0s"),
])
def test_format_duration_shows_up_to_two_units(delta, expected):
    assert format_duration(delta) == expected


def test_moment_is_iso_8601_and_utc_without_a_zone():
    assert parse_moment("2026-06-01T12:00:00") == datetime(2026, 6, 1, 12, tzinfo=UTC)
    assert parse_moment("2026-06-01T12:00:00Z") == datetime(2026, 6, 1, 12, tzinfo=UTC)
    assert parse_moment("2026-06-01T14:00:00+02:00") == datetime(2026, 6, 1, 12, tzinfo=UTC)


def test_bad_moment_is_rejected():
    with pytest.raises(ValueError):
        parse_moment("yesterday")


@pytest.mark.parametrize("url, local", [
    ("http://127.0.0.1:8000/", True),
    ("http://localhost:8000/", True),
    ("http://[::1]:8000/", True),
    ("http://127.5.4.3/", True),
    ("https://example.com/", False),
    ("http://10.0.0.5:8000/", False),
    ("not a url", False),
])
def test_is_local(url, local):
    assert is_local(url) is local


def test_real_time_needs_no_clock():
    assert PageClock.for_visit(["https://example.com/"]) is None


def test_age_starts_the_page_that_long_after_the_session_began():
    clock = PageClock.for_visit(
        ["http://127.0.0.1:8000/"], created_at=CREATED, age=timedelta(days=30)
    )
    assert clock.start == datetime(2026, 1, 31, 12, tzinfo=UTC)


def test_simulated_time_is_refused_outside_test_environments():
    with pytest.raises(ClockNotAuthorizedError) as excinfo:
        PageClock.for_visit(
            ["http://127.0.0.1:8000/", "https://example.com/"],
            created_at=CREATED, age=timedelta(days=1),
        )
    message = str(excinfo.value)
    assert "https://example.com/" in message and "not a local address" in message
    assert "--authorized" in message            # the way out is named


def test_an_authorized_environment_may_simulate_time():
    clock = PageClock.for_visit(
        ["https://staging.example.com/"], now="2026-06-01T12:00:00", authorized=True
    )
    assert clock.start == datetime(2026, 6, 1, 12, tzinfo=UTC)


def test_age_and_now_are_alternatives():
    with pytest.raises(ValueError):
        PageClock.for_visit(["http://127.0.0.1/"], created_at=CREATED,
                            age=timedelta(days=1), now="2026-06-01T12:00:00")


def test_age_needs_the_sessions_start():
    with pytest.raises(ValueError):
        PageClock.for_visit(["http://127.0.0.1/"], age=timedelta(days=1))


def test_install_starts_the_page_clock():
    page = FakePage(FakeContext(None))
    clock = PageClock(start=datetime(2026, 1, 31, 12, tzinfo=UTC))

    asyncio.run(clock.install(page))

    assert page.clock.installs == [clock.start]


def test_install_names_a_playwright_without_the_clock_api():
    page = FakePage(FakeContext(None))
    page.clock = None
    with pytest.raises(BrowserError) as excinfo:
        asyncio.run(PageClock(start=datetime(2026, 1, 31, tzinfo=UTC)).install(page))
    assert "1.45" in str(excinfo.value)
