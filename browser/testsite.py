"""A local test site for the session lifecycle and workflow acceptance.

`LocalTestSite` serves a small site on 127.0.0.1 that behaves like a real
one where it matters for sessions:

- the first visit stamps a first-seen time in local storage and gets a
  session cookie; later visits report how old the session is (the
  ``sessionReport()`` the tool reads), split into the page's view (its
  clock, which a :class:`browser.clock.PageClock` can move) and the
  server's view (the server's clock, which nothing moves);
- accounts can be created (``/signup``), verified through a token
  "delivered" to ``/api/inbox`` (standing in for an email), and used to
  log in (``/login``). Logging in sets an auth cookie;
- a brand-new server session cannot log in until it is
  ``login_min_age_s`` old (the site's own trust rule, on the server's
  real clock). A session that already carries the auth cookie is not
  asked again;
- with ``human_verification`` on, signing up asks for a one-time code
  that the site shows only on its own "console"
  (:meth:`LocalTestSite.human_code`) - a person reads it and types it
  in. There is no route that hands it to a client: that is the point.
  It is the stand-in for a check only a human can satisfy, so the
  acceptance run can measure what the engine does when it meets one.

:func:`lifecycle_demo` narrates the session lifecycle;
``python -m fleet sessions demo`` is its command-line form. The
acceptance workflow (``browser.acceptance``) drives the account flow
through the project's own workflow engine. Nothing here contacts
anything but this machine.
"""

import html
import json
import logging
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from .profiles import (
    TEST,
    ProfileStore,
    format_pairs,
    restore,
    snapshot,
    visit_profile,
)

logger = logging.getLogger(__name__)

COOKIE = "tw_server_session"
COOKIE_MAX_AGE_S = 30 * 86400          # the server's session lives 30 days
AUTH_COOKIE = "tw_auth"
AUTH_MAX_AGE_S = 30 * 86400            # the logged-in state lives 30 days too
TOKEN_DAYS = 30                        # the page's token lives this long

PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Toolintheworks test site</title>
<style>
  body { font: 15px/1.5 system-ui, sans-serif; max-width: 44rem; margin: 3rem auto;
         padding: 0 1rem; color: #1c1c1c; }
  pre { background: #f3f3f3; padding: 1rem; border-radius: 6px; }
  h1 { font-size: 1.3rem; }
  form { margin: 1rem 0; display: grid; gap: .5rem; max-width: 20rem; }
</style>
</head>
<body>
<h1>Toolintheworks test site</h1>
<p>Local stand-in for a site with session logic. Nothing here leaves this machine.</p>
<pre id="out"></pre>
<p><a href="/signup">Sign up</a> | <a href="/login">Log in</a> | <a href="/me">Who am I</a></p>
<script>window.SERVER_SESSION = __SERVER_SESSION__;</script>
<script>
(() => {
  const DAY_MS = 86400000;
  const TOKEN_DAYS = 30;            // the page's token lives this long
  const now = Date.now();            // the page's clock: real, or simulated
  let firstSeen = Number(localStorage.getItem("tw_first_seen"));
  const returning = Number.isFinite(firstSeen) && firstSeen > 0;
  if (!returning) firstSeen = now;
  const visits = (Number(localStorage.getItem("tw_visits")) || 0) + 1;
  // age in whole hundredths of a day: the page acts on the number it reports
  const ageDays = Math.round((now - firstSeen) / DAY_MS * 100) / 100;

  let token;
  if (localStorage.getItem("tw_token") !== "issued-at-" + firstSeen) {
    token = returning ? "renewed" : "issued";   // no token for this session yet
    localStorage.setItem("tw_token", "issued-at-" + firstSeen);
  } else if (ageDays >= TOKEN_DAYS) {
    token = "expired";
  } else {
    token = "valid";
  }

  localStorage.setItem("tw_first_seen", String(firstSeen));
  localStorage.setItem("tw_visits", String(visits));

  window.sessionReport = () => ({
    returning,
    visits,
    age_days: ageDays,
    token,
    page_now: new Date(now).toISOString(),
    server: window.SERVER_SESSION || null,
  });
  document.getElementById("out").textContent =
    JSON.stringify(window.sessionReport(), null, 2);
})();
</script>
</body>
</html>
"""


def _quote(text: str) -> str:
    return html.escape(text, quote=True)


def _page(title: str, body: str) -> str:
    return (f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>{title}</title></head>
<body><h1>{title}</h1>
{body}
<p><a href="/">Home</a></p></body></html>""")


def _form(action: str, heading: str) -> str:
    return _page(heading, f"""
<form method="GET" action="{action}">
  <input name="user" placeholder="username" aria-label="username">
  <input name="pass" type="password" placeholder="password" aria-label="password">
  <button type="submit">{heading}</button>
</form>""")


def _code_form(user: str = "") -> str:
    """The form a person fills in: the code is on the server's console."""
    return _page("Enter the code", f"""
<p data-marker="code-required">This site asks new accounts for a one-time
code{_quote(f' for {user}') if user else ''}. It is shown on the server's console - a
person reads it and types it in here.</p>
<form method="GET" action="/verify">
  <input name="user" value="{_quote(user)}" aria-label="username">
  <input name="code" aria-label="code" autocomplete="off">
  <button type="submit">Verify</button>
</form>""")


def _cookie_value(header: str | None, name: str) -> str | None:
    for part in (header or "").split(";"):
        key, _, value = part.strip().partition("=")
        if key == name:
            return value
    return None


def _one(query: dict, key: str) -> str:
    return (query.get(key) or [""])[0].strip()


class _Handler(BaseHTTPRequestHandler):
    server_version = "ToolintheworksLocalTestSite/1.2"

    def do_GET(self):
        parts = urlsplit(self.path)
        path, query = parts.path, parse_qs(parts.query)
        if path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return
        routes = {
            "/": self._home, "/index.html": self._home,
            "/signup": self._signup, "/login": self._login,
            "/me": self._me, "/logout": self._logout, "/verify": self._verify,
            "/api/state": self._api_state, "/api/inbox": self._api_inbox,
        }
        route = routes.get(path)
        if route is None:
            self.send_error(404)
            return
        site: LocalTestSite = self.server.site
        route(site, query)

    # -- responses ---------------------------------------------------

    def _send(self, body: str, *, headers: list = (), content_type: str = "text/html; charset=utf-8"):
        payload = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")   # a profile must ask again
        for header in headers:
            self.send_header(*header)
        self.end_headers()
        self.wfile.write(payload)

    def _json(self, data) -> None:
        self._send(json.dumps(data), content_type="application/json")

    # -- session helpers ---------------------------------------------
    #
    # site._lock is re-entrant: these take it, and so do the routes that
    # call them. With a plain lock a route holding it would wait on itself
    # for ever - which is exactly what happened once.

    def _session(self, site: "LocalTestSite", *, create: bool):
        """The caller's server session: (id, record). The record is None
        when the caller has no cookie and none is created for it."""
        session_id = _cookie_value(self.headers.get("Cookie"), COOKIE)
        with site._lock:
            session = site._sessions.get(session_id) if session_id else None
            if session is None and create:
                session_id = secrets.token_hex(8)
                session = {"first_seen": time.time(), "visits": 0}
                site._sessions[session_id] = session
            return session_id, session

    def _auth(self, site: "LocalTestSite") -> str | None:
        """The user this request is authenticated as, if any."""
        user = _cookie_value(self.headers.get("Cookie"), AUTH_COOKIE)
        with site._lock:
            if user in site._accounts:
                return user
        return None

    def _account(self, site: "LocalTestSite", user: str) -> dict | None:
        with site._lock:
            account = site._accounts.get(user)
            return dict(account) if account else None

    # -- routes -------------------------------------------------------

    def _home(self, site: "LocalTestSite", query) -> None:
        session_id, session = self._session(site, create=True)
        with site._lock:
            session["visits"] += 1
            age_days = (time.time() - session["first_seen"]) / 86400
            first_seen = datetime.fromtimestamp(
                session["first_seen"], timezone.utc).isoformat(timespec="seconds")

        body = PAGE.replace("__SERVER_SESSION__", json.dumps({
            "visits": session["visits"],
            "age_days": round(age_days, 4),
            "first_seen": first_seen,
        })).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        # a persistent profile must ask again, or the server would miss visits
        self.send_header("Cache-Control", "no-store")
        self.send_header("Set-Cookie", f"{COOKIE}={session_id}; Max-Age={COOKIE_MAX_AGE_S}; Path=/")
        self.end_headers()
        self.wfile.write(body)

    def _signup(self, site: "LocalTestSite", query) -> None:
        user, password = _one(query, "user"), _one(query, "pass")
        if not user or not password:
            self._send(_form("/signup", "Sign up"))
            return
        with site._lock:
            taken = user in site._accounts
            if not taken:
                site._accounts[user] = {
                    "password": password, "verified": False,
                    # the email stand-in, or the code only a person can read
                    "token": None if site.human_verification else secrets.token_hex(8),
                    "code": secrets.token_hex(3) if site.human_verification else None,
                }
        if taken:
            self._send(_page("Username taken",
                             f"<p data-marker=\"taken\">The username {_quote(user)} is "
                             "already in use.</p>"))
        elif site.human_verification:
            self._send(_code_form(user))
        else:
            self._send(_page("Account created",
                             f"<p data-marker=\"created\">Account created for {_quote(user)}. "
                             "The verification link is waiting at <a href=\"/api/inbox?user="
                             f"{user}\">the inbox</a> (standing in for an email).</p>"))

    def _verify(self, site: "LocalTestSite", query) -> None:
        token, code, user = _one(query, "token"), _one(query, "code"), _one(query, "user")
        if not token and not code:
            self._send(_code_form(user))       # a person arriving with a code
            return
        if code:
            with site._lock:
                account = site._accounts.get(user)
                matched = bool(account and account.get("code") and account["code"] == code)
                if matched:
                    account["verified"], account["code"] = True, None
            if matched:
                self._send(_page("Verified", "<p data-marker=\"verified\">The code was "
                                              "accepted. You can log in now.</p>"))
            else:
                self._send(_page("Wrong code", "<p data-marker=\"wrong-code\">That is not "
                                               "the code on the console.</p>"))
            return
        with site._lock:
            for account in site._accounts.values():
                if account["token"] is not None and account["token"] == token:
                    account["verified"] = True
                    break
            else:
                self._send(_page("Unknown token", "<p>Unknown verification token.</p>"))
                return
        self._send(_page("Verified", "<p data-marker=\"verified\">The account is verified. "
                                     "You can log in now.</p>"))

    def _login(self, site: "LocalTestSite", query) -> None:
        user, password = _one(query, "user"), _one(query, "pass")
        if not user or not password:
            self._send(_form("/login", "Log in"))
            return
        account = self._account(site, user)
        _, session = self._session(site, create=False)
        gate = site.login_min_age_s
        if account is None:
            self._send(_page("No such account", f"<p data-marker=\"no-account\">No account "
                                                 f"for {_quote(user)}.</p>"))
            return
        if account["password"] != password:
            self._send(_page("Wrong password", "<p data-marker=\"wrong-password\">Wrong "
                                                "password.</p>"))
            return
        if not account["verified"]:
            self._send(_page("Not verified", "<p data-marker=\"unverified\">The account is "
                                              "not verified yet.</p>"))
            return
        if self._auth(site) == user:
            self._send(_page("Signed in", f"<p data-marker=\"signed-in\">Already signed in "
                                          f"as {_quote(user)}.</p>"))
            return
        # the site's trust rule: a brand-new server session cannot log in yet
        age = None if session is None else time.time() - session["first_seen"]
        if age is None or age < gate:
            waiting = "unknown" if age is None else f"{age:.1f}s"
            self._send(_page("Locked",
                             f"<p data-marker=\"locked\">Not yet: this server session is "
                             f"{waiting} old and must be {gate:.1f}s old before it can log "
                             "in. Come back shortly.</p>"))
            return
        self._send(_page("Signed in", f"<p data-marker=\"signed-in\">Signed in as "
                                      f"{_quote(user)}.</p>"),
                   headers=[("Set-Cookie",
                             f"{AUTH_COOKIE}={user}; Max-Age={AUTH_MAX_AGE_S}; Path=/")])

    def _me(self, site: "LocalTestSite", query) -> None:
        user = self._auth(site)
        if user is None:
            self._send(_page("Not signed in", "<p>Not signed in.</p>"))
        else:
            self._send(_page("Signed in", f"<p data-marker=\"user\">Signed in as "
                                          f"{_quote(user)}.</p>"))

    def _logout(self, site: "LocalTestSite", query) -> None:
        self._send(_page("Signed out", "<p>Signed out.</p>"),
                   headers=[("Set-Cookie", f"{AUTH_COOKIE}=; Max-Age=0; Path=/")])

    def _api_state(self, site: "LocalTestSite", query) -> None:
        user = _one(query, "user")
        account = self._account(site, user)
        _, session = self._session(site, create=False)
        self._json({
            "user": user,
            "exists": account is not None,
            "verified": account["verified"] if account else False,
            "signed_in_as": self._auth(site),
            "session_age_s": (round(time.time() - session["first_seen"], 3)
                              if session is not None else None),
            "login_min_age_s": site.login_min_age_s,
        })

    def _api_inbox(self, site: "LocalTestSite", query) -> None:
        user = _one(query, "user")
        account = self._account(site, user)
        if account is None:
            self._json({"user": user, "exists": False, "verified": False, "link": None,
                        "human_verification": False})
        elif account["verified"]:
            self._json({"user": user, "exists": True, "verified": True, "link": None,
                        "human_verification": False})
        elif account.get("code"):
            self._json({"user": user, "exists": True, "verified": False, "link": None,
                        "human_verification": True})
        else:
            self._json({"user": user, "exists": True, "verified": False,
                        "link": f"/verify?token={account['token']}",
                        "human_verification": False})

    def log_message(self, *args):
        pass  # a test site should not talk over the tool using it


class LocalTestSite:
    """One local test site. :meth:`serve` starts one, ``close()`` stops it."""

    def __init__(self, *, login_min_age_s: float = 2.0, human_verification: bool = False):
        #: the trust rule's threshold, on the server's real clock. Change it
        #: while running to make the site stricter or to let it "recover".
        self.login_min_age_s = float(login_min_age_s)
        #: when set, new accounts need the one-time code from :meth:`human_code`
        self.human_verification = bool(human_verification)
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._sessions: dict[str, dict] = {}
        self._accounts: dict[str, dict] = {}
        self._lock = threading.RLock()      # routes call helpers that take it too

    @property
    def base_url(self) -> str:
        if self._server is None:
            raise RuntimeError("The test site is not running.")
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    @property
    def session_count(self) -> int:
        """Sessions the server has started (a new one per unknown cookie)."""
        return len(self._sessions)

    @property
    def account_count(self) -> int:
        return len(self._accounts)

    def human_code(self, user: str) -> str | None:
        """The one-time code the site shows on its console for ``user``.

        In-process only, on purpose: a workflow driving a browser has no
        route to this, so it cannot read the code. The acceptance suite
        calls it where a person would look at the console.
        """
        with self._lock:
            account = self._accounts.get(user)
            return account.get("code") if account else None

    def start(self) -> "LocalTestSite":
        if self._server is not None:
            return self
        server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        server.daemon_threads = True
        server.site = self
        self._thread = threading.Thread(target=server.serve_forever, name="testsite", daemon=True)
        self._thread.start()
        self._server = server
        logger.info("Test site listening on %s", self.base_url)
        return self

    def close(self) -> None:
        if self._server is None:
            return
        self._server.shutdown()
        self._server.server_close()
        self._thread = None
        self._server = None

    def __enter__(self) -> "LocalTestSite":
        return self.start()

    def __exit__(self, *exc) -> bool:
        self.close()
        return False

    @classmethod
    def serve(cls) -> "LocalTestSite":
        return cls().start()


def _narrate(say, visited: dict) -> None:
    report = visited["report"] or {}
    page = {key: value for key, value in report.items() if key != "server"}
    if "page_now" in page:
        page["page_now"] = str(page["page_now"])[:19] + "Z"
    say("   page:   " + format_pairs(page))
    if isinstance(report.get("server"), dict):
        say("   server: " + format_pairs({k: v for k, v in report["server"].items() if k != "first_seen"}))


async def lifecycle_demo(store: ProfileStore, *, headless: bool = True, say=print) -> dict:
    """Run the session lifecycle against a local test site, narrating each step.

    Creates the profiles ``demo`` and ``demo-copy`` in ``store``. Returns
    what the page reported at every step (``first``, ``again``, ``aged``,
    ``restored``, ``expired``) plus the snapshot counts, so a test can
    check the demo without reading its output.
    """
    name, copy = "demo", "demo-copy"
    store.create(name, kind=TEST, renew_after_s=7 * 86400)   # test profiles: the demo moves clocks
    results: dict = {}
    with LocalTestSite() as site:
        url = site.base_url + "/"
        results["url"] = url
        say(f"Local test site: {url} (served by this process - nothing leaves this machine)")

        say("\n1. First open - a new session")
        results["first"] = await visit_profile(store, name, url, headless=headless)
        _narrate(say, results["first"])

        say("\n2. Opened again - the same session continues; nothing happened in between")
        results["again"] = await visit_profile(store, name, url, headless=headless)
        _narrate(say, results["again"])

        say("\n3. Opened with a simulated age of 30d - only the page's clock moved")
        results["aged"] = await visit_profile(
            store, name, url, age=timedelta(days=30), headless=headless)
        _narrate(say, results["aged"])

        snapshot_path = store.root / f"{name}-snapshot.json"
        results["snapshot"] = await snapshot(store, name, snapshot_path, headless=headless)
        say(f"\n4. Snapshot saved: {snapshot_path} "
            f"({results['snapshot']['cookies']} cookie(s), "
            f"{results['snapshot']['origins']} origin(s))")

        store.create(copy, kind=TEST, renew_after_s=7 * 86400)
        await restore(store, copy, snapshot_path, headless=headless)
        say(f"\n5. Restored into '{copy}' from the snapshot, opened with a simulated "
            "age of 30d - the numbers of step 3, one visit later")
        results["restored"] = await visit_profile(
            store, copy, url, age=timedelta(days=30), headless=headless)
        _narrate(say, results["restored"])

        aged = await restore(store, copy, snapshot_path, age=timedelta(days=45), headless=headless)
        say(f"\n6. Restored with the cookies 45 days older ({aged['expired']} expired: the "
            "server's session cookie lives 30 days), opened with a simulated age of 45d")
        results["expired"] = await visit_profile(
            store, copy, url, age=timedelta(days=45), headless=headless)
        _narrate(say, results["expired"])
    return results
