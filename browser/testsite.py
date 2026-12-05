"""A local test site for the session lifecycle.

`LocalTestSite` serves one page on 127.0.0.1 that behaves like a site with
session logic: the first visit stamps a first-seen time in local storage
and gets a session cookie; later visits report how old the session is.

The page exposes ``window.sessionReport()`` - what
:func:`browser.profiles.visit` prints - with two views side by side:

- the page's own numbers, computed with the page's clock. That is the
  part a :class:`browser.clock.PageClock` can simulate;
- ``server``: what the server saw and stamped. The server's clock always
  runs for real.

:func:`lifecycle_demo` runs the whole lifecycle against the site and
narrates every step; ``python -m fleet sessions demo`` is its command-line
form. Nothing here contacts anything but this machine.
"""

import json
import logging
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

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
</style>
</head>
<body>
<h1>Toolintheworks test site</h1>
<p>Local stand-in for a site with session logic. Nothing here leaves this machine.</p>
<pre id="out"></pre>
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


def _cookie_value(header: str | None, name: str) -> str | None:
    for part in (header or "").split(";"):
        key, _, value = part.strip().partition("=")
        if key == name:
            return value
    return None


class _Handler(BaseHTTPRequestHandler):
    server_version = "ToolintheworksLocalTestSite/1.0"

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return
        if path not in ("/", "/index.html"):
            self.send_error(404)
            return

        site: LocalTestSite = self.server.site
        session_id = _cookie_value(self.headers.get("Cookie"), COOKIE)
        with site._lock:
            session = site._sessions.get(session_id) if session_id else None
            if session is None:
                session_id = secrets.token_hex(8)
                session = {"first_seen": time.time(), "visits": 0}
                site._sessions[session_id] = session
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

    def log_message(self, *args):
        pass  # a test site should not talk over the tool using it


class LocalTestSite:
    """One local test site. :meth:`serve` starts one, ``close()`` stops it."""

    def __init__(self):
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._sessions: dict[str, dict] = {}
        self._lock = threading.Lock()

    @property
    def base_url(self) -> str:
        if self._server is None:
            raise RuntimeError("The test site is not running.")
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    @property
    def session_count(self) -> int:
        """Sessions the server has started (a new one per unknown cookie)."""
        return len(self._sessions)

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
