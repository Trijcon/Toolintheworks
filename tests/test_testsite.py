"""Tests for the bundled local test site (plain HTTP - no browser)."""

import http.cookiejar
import json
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


def get(opener, url, timeout: float = 5.0):
    """(status, text, headers). The timeout matters: a route that waits on
    the site's lock for ever must fail here, not hang the test."""
    with opener.open(url, timeout=timeout) as response:
        return response.status, response.read().decode("utf-8"), response.headers


def data(opener, url) -> dict:
    return json.loads(get(opener, url)[1])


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


# -- accounts, the trust gate and the human gate --------------------------------


def test_the_account_flow_signs_in_and_out():
    with LocalTestSite(login_min_age_s=0.0) as site:
        me = client(http.cookiejar.CookieJar())
        base = site.base_url

        get(me, base + "/")                                  # starts the server session
        stranger = data(me, base + "/api/state?user=amy")
        assert stranger == {"user": "amy", "exists": False, "verified": False,
                            "signed_in_as": None, "login_min_age_s": 0.0,
                            "session_age_s": stranger["session_age_s"]}
        assert isinstance(stranger["session_age_s"], float)

        status, page, _ = get(me, base + "/signup?user=amy&pass=pw-1")
        assert status == 200 and 'data-marker="created"' in page
        assert site.account_count == 1
        assert 'data-marker="taken"' in get(me, base + "/signup?user=amy&pass=pw-2")[1]
        assert site.account_count == 1

        # the account exists but is not verified yet
        assert 'data-marker="unverified"' in get(me, base + "/login?user=amy&pass=pw-1")[1]
        inbox = data(me, base + "/api/inbox?user=amy")
        assert inbox["link"].startswith("/verify?token=") and not inbox["human_verification"]
        assert "Unknown verification token" in get(me, base + "/verify?token=nope")[1]
        assert 'data-marker="verified"' in get(me, base + inbox["link"])[1]
        assert data(me, base + "/api/inbox?user=amy")["verified"] is True

        assert 'data-marker="wrong-password"' in get(me, base + "/login?user=amy&pass=no")[1]
        assert 'data-marker="no-account"' in get(me, base + "/login?user=zoe&pass=pw-1")[1]
        _, page, headers = get(me, base + "/login?user=amy&pass=pw-1")
        assert 'data-marker="signed-in"' in page and "tw_auth=amy" in headers["Set-Cookie"]
        assert data(me, base + "/api/state?user=amy")["signed_in_as"] == "amy"
        assert 'data-marker="user"' in get(me, base + "/me")[1]

        get(me, base + "/logout")
        assert data(me, base + "/api/state?user=amy")["signed_in_as"] is None
        assert "Not signed in" in get(me, base + "/me")[1]


def test_a_brand_new_server_session_cannot_log_in_until_it_is_old_enough():
    with LocalTestSite(login_min_age_s=3600.0) as site:
        me = client(http.cookiejar.CookieJar())
        base = site.base_url
        get(me, base + "/")                      # the home page starts the server session
        get(me, base + "/signup?user=ben&pass=pw-1")
        get(me, base + data(me, base + "/api/inbox?user=ben")["link"])

        _, page, _ = get(me, base + "/login?user=ben&pass=pw-1")
        assert 'data-marker="locked"' in page and "0.0s old" in page
        # a caller with no session cookie at all is told the same
        _, page, _ = get(client(), base + "/login?user=ben&pass=pw-1")
        assert 'data-marker="locked"' in page and "unknown" in page
        # once the rule is lifted, the same session may log in
        site.login_min_age_s = 0.0
        assert 'data-marker="signed-in"' in get(me, base + "/login?user=ben&pass=pw-1")[1]


def test_the_human_gate_hands_the_code_to_no_client():
    with LocalTestSite(human_verification=True, login_min_age_s=0.0) as site:
        me = client(http.cookiejar.CookieJar())
        base = site.base_url

        _, page, _ = get(me, base + "/signup?user=cyd&pass=pw-1")
        assert 'data-marker="code-required"' in page and 'action="/verify"' in page
        code = site.human_code("cyd")
        assert code and code not in page                  # only the "console" has it
        assert data(me, base + "/api/inbox?user=cyd") == {
            "user": "cyd", "exists": True, "verified": False, "link": None,
            "human_verification": True}
        assert site.human_code("nobody") is None

        # a person arriving with a code gets a form; the wrong code is refused
        assert 'data-marker="code-required"' in get(me, base + "/verify")[1]
        assert 'data-marker="wrong-code"' in get(me, base + "/verify?user=cyd&code=nope")[1]
        assert 'data-marker="verified"' in get(me, base + f"/verify?user=cyd&code={code}")[1]
        assert site.human_code("cyd") is None             # one-time
        get(me, base + "/")                      # logging in needs a server session
        assert 'data-marker="signed-in"' in get(
            me, base + "/login?user=cyd&pass=pw-1")[1]
