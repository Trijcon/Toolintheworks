"""The session lifecycle against a real browser, on the bundled local site.

Opt in with TOOLINTHEWORKS_LIVE=1. These start Chromium headless and talk
only to 127.0.0.1. They are the check that state really survives a browser
restart, and that a simulated age reaches the page and nothing else.
"""

import asyncio
import json
import os
import time
from datetime import timedelta

import pytest

from browser.exceptions import ClockNotAuthorizedError
from browser.profiles import ProfileStore, load_state, restore, snapshot, visit_profile
from browser.testsite import LocalTestSite, lifecycle_demo

pytestmark = pytest.mark.skipif(
    not os.environ.get("TOOLINTHEWORKS_LIVE"),
    reason="starts a real browser: set TOOLINTHEWORKS_LIVE=1 to run",
)


@pytest.fixture
def site():
    with LocalTestSite() as site:
        yield site


@pytest.fixture
def store(tmp_path):
    with ProfileStore(tmp_path / "profiles") as store:
        yield store


def test_the_session_survives_closing_the_browser(store, site):
    store.create("t")
    url = site.base_url + "/"

    first = asyncio.run(visit_profile(store, "t", url))
    again = asyncio.run(visit_profile(store, "t", url))

    assert first["report"]["returning"] is False and first["report"]["token"] == "issued"
    assert again["report"]["returning"] is True and again["report"]["token"] == "valid"
    assert again["report"]["visits"] == 2
    # the server recognised the cookie the first visit was given
    assert [visited["report"]["server"]["visits"] for visited in (first, again)] == [1, 2]
    assert site.session_count == 1
    assert store.get("t").opens == 2


def test_a_simulated_age_reaches_the_page_and_nothing_else(store, site):
    store.create("t")
    url = site.base_url + "/"
    asyncio.run(visit_profile(store, "t", url))
    started = store.get("t").created_at

    aged = asyncio.run(visit_profile(store, "t", url, age=timedelta(days=30)))

    page = aged["report"]
    assert abs(page["age_days"] - 30) < 0.01
    assert page["token"] == "expired"                  # its 30-day lifetime is over
    # the server's clock never moved: it counts a visit and sees no age
    assert page["server"]["visits"] == 2 and page["server"]["age_days"] < 0.01
    assert aged["clock"].start.timestamp() == pytest.approx(started + 30 * 86400)
    assert store.get("t").age() < timedelta(minutes=1)  # the tool's own record stays true


def test_simulated_time_is_refused_for_another_site_before_any_launch(store):
    store.create("t")

    with pytest.raises(ClockNotAuthorizedError):
        asyncio.run(visit_profile(store, "t", "https://example.com/", age=timedelta(days=1)))

    assert store.get("t").opens == 0


def test_a_snapshot_restores_into_another_profile_and_reproduces_the_state(
        store, site, tmp_path):
    store.create("t")
    url = site.base_url + "/"
    asyncio.run(visit_profile(store, "t", url))
    path = tmp_path / "state.json"

    result = asyncio.run(snapshot(store, "t", path))

    assert result == {"path": str(path), "cookies": 1, "origins": 1}
    state, note = load_state(path)
    assert note["profile"] == "t"
    assert state["origins"][0]["origin"] == site.base_url

    def numbers(visited):
        page = visited["report"]
        return page["visits"], round(page["age_days"], 2), page["token"]

    store.create("copy")
    asyncio.run(restore(store, "copy", path))
    first = asyncio.run(visit_profile(store, "copy", url, age=timedelta(days=30)))
    # back to the same state, then the same numbers again
    asyncio.run(restore(store, "copy", path))
    second = asyncio.run(visit_profile(store, "copy", url, age=timedelta(days=30)))

    assert numbers(first) == numbers(second) == (2, 30.0, "expired")
    # the restored profile continues the captured session as the server sees it
    assert first["report"]["server"]["visits"] == 2
    assert store.get("copy").created_at == pytest.approx(store.get("t").created_at)


def test_restoring_with_an_age_lapses_cookies_on_the_real_clock(store, site, tmp_path):
    store.create("t")
    url = site.base_url + "/"
    asyncio.run(visit_profile(store, "t", url))
    path = tmp_path / "state.json"
    asyncio.run(snapshot(store, "t", path))
    store.create("old")

    restored = asyncio.run(restore(store, "old", path, age=timedelta(days=45)))
    visited = asyncio.run(visit_profile(store, "old", url, age=timedelta(days=45)))

    assert restored["expired"] == 1                    # the 30-day session cookie
    assert visited["report"]["age_days"] == pytest.approx(45, abs=0.01)
    assert visited["report"]["server"]["visits"] == 1  # a new server session
    assert site.session_count == 2


def test_restore_needs_nothing_from_the_site(store, tmp_path):
    """A state captured from an origin that is not running still restores."""
    gone = "http://127.0.0.1:9"
    state = {"cookies": [], "origins": [
        {"origin": gone, "localStorage": [{"name": "k", "value": "v"}]}]}
    path = tmp_path / "gone.json"
    path.write_text(json.dumps(state), encoding="utf-8")
    store.create("t")
    before = time.time()

    asyncio.run(restore(store, "t", path))

    assert time.time() - before < 20                 # nothing waited on a connection
    assert store.get("t").origins == [gone]


def test_the_demo_tells_the_same_story(store):
    lines = []
    results = asyncio.run(lifecycle_demo(store, say=lines.append))

    assert results["first"]["report"]["returning"] is False
    assert results["again"]["report"]["returning"] is True
    assert results["aged"]["report"]["age_days"] == 30
    assert results["aged"]["report"]["server"]["age_days"] < 0.01
    assert {k: v for k, v in results["snapshot"].items() if k != "path"} == {
        "cookies": 1, "origins": 1}
    assert results["restored"]["report"]["visits"] == 4
    assert results["restored"]["report"]["age_days"] == 30
    assert results["expired"]["report"]["age_days"] == 45
    assert results["expired"]["report"]["server"]["visits"] == 1
    assert sum(line.startswith("   page:") for line in lines) == 5
