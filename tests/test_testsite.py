"""Tests for the bundled local test site (plain HTTP - no browser)."""

import http.cookiejar
import urllib.error
import urllib.request

import pytest

from browser.testsite import LocalTestSite


def client(cookies: http.cookiejar.CookieJar | None = None):
    """A caller that never goes through a system proxy on its way to 127.0.0.1."""
    handlers = [urllib.request.ProxyHandler({})]
    if cookies is not None:
        handlers.append(urllib.request.HTTPCookieProcessor(cookies))
    return urllib.request.build_opener(*handlers)


def test_first_visit_starts_a_session_and_later_visits_are_counted():
    with LocalTestSite() as site:
        assert site.base_url.startswith("http://127.0.0.1:")
        returning = client(http.cookiejar.CookieJar())

        with returning.open(site.base_url + "/") as response:
            first = response.read().decode("utf-8")
            assert response.headers["Cache-Control"] == "no-store"
            assert "tw_server_session=" in response.headers["Set-Cookie"]

        assert "__SERVER_SESSION__" not in first          # the server's part was filled in
        assert "window.sessionReport" in first
        assert '"visits": 1' in first

        with returning.open(site.base_url + "/") as response:
            again = response.read().decode("utf-8")
        assert '"visits": 2' in again                      # the cookie carried the session
        assert site.session_count == 1

        # a caller without the cookie is a new session to the server
        with client().open(site.base_url + "/") as response:
            stranger = response.read().decode("utf-8")
        assert '"visits": 1' in stranger
        assert site.session_count == 2


def test_unknown_paths_are_not_found():
    with LocalTestSite() as site:
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            client().open(site.base_url + "/nope")
        assert excinfo.value.code == 404


def test_base_url_needs_a_running_site_and_close_is_idempotent():
    site = LocalTestSite()
    with pytest.raises(RuntimeError):
        _ = site.base_url

    started = LocalTestSite.serve()
    try:
        assert started.base_url.startswith("http://127.0.0.1:")
        assert started.start() is started                   # starting twice changes nothing
    finally:
        started.close()
    started.close()
    with pytest.raises(RuntimeError):
        _ = started.base_url
