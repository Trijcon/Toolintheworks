"""End-to-end CLI tests for `python -m app workflow run|resume signup`.

Everything external is faked - browser, OS input, captcha solver, the
username API, Roblox's session API - so these exercise the command line
itself: argument handling, what gets recorded, exit codes, and resume.
"""

import asyncio
import logging
from types import SimpleNamespace

import pytest

import app.cli as cli
from app.database import connect
from app.runs import WorkflowRunStore
from app.stores import AccountStore, RegistrationStore
from logger import _VERBOSE_PACKAGES


class FakeCliDriver:
    """Stands in for OSFormDriver; ``outcome`` is the page's reaction."""

    SIGNUP_URL = "https://www.roblox.com/createaccount"

    def __init__(self, outcome="submitted"):
        self.outcome = outcome
        self.errors = ["Username is already in use"]
        self.hold_clears = False             # does a human complete the hold?
        self.open_count = 0
        self.submit_count = 0
        self.hold_waits = 0
        self.username = None
        self.password = None
        self.shots = []

    async def open_signup(self):
        self.open_count += 1
        return None

    async def set_birthday(self, *args):
        return None

    async def fill_username(self, username):
        self.username = username
        return True

    async def fill_password(self, password):
        self.password = password
        return True

    async def pick_gender(self):
        return None

    async def submit(self):
        self.submit_count += 1
        return True

    async def wait_outcome(self, timeout_s=45.0):
        url = self.SIGNUP_URL if self.outcome != "submitted" else "https://www.roblox.com/"
        errors = self.errors if self.outcome == "error" else []
        return {"outcome": self.outcome, "url": url, "errors": list(errors)}

    async def challenge_present(self):
        return self.outcome == "challenge"

    async def wait_challenge_cleared(self, timeout_s=300):
        self.hold_waits += 1
        if self.hold_clears:
            self.outcome = "submitted"
            return True
        return False                    # nobody is at the keyboard

    async def form_errors(self):
        return []

    async def screenshot(self, path):
        self.shots.append(path)

    async def evaluate(self, script, arg=None):        # _session_facts()
        return {"ua": "SolverUA/1.0", "platform": "Linux x86_64", "webdriver": True,
                "screen": "1280x1024", "view": "1280x720", "window": "1280x807"}

    @property
    def page(self):
        return self            # the CLI screenshots driver.page


class FakeSession:
    def __init__(self):
        self.pages = [object()]
        self.session_kwargs = {}
        self.cookies_added = []
        self.context = SimpleNamespace(add_cookies=self._add_cookies)

    async def _add_cookies(self, cookies):
        self.cookies_added.extend(cookies)


class FakeBrowserManager:
    """Replaces browser.manager.BrowserManager; keeps the last session."""
    last = None

    def __init__(self, headless=False, timeout_ms=30000, **kwargs):
        self.headless = headless
        self.shared = kwargs.get("shared", True)
        self.session = FakeSession()
        self.persistent_opens = []          # (profile directory, launch options)
        FakeBrowserManager.last = self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def new_session(self, **kwargs):
        self.session.session_kwargs = kwargs
        return self.session

    async def persistent_session(self, path, **kwargs):
        self.persistent_opens.append((path, kwargs))
        return await self.new_session(**kwargs)


class World:
    """Collects what the fakes were asked to do."""

    def __init__(self):
        self.driver = FakeCliDriver()
        self.solves = 0
        self.solve_error = None            # set to make the captcha solve fail
        self.signed_in_as = SimpleNamespace(username="someone", user_id=42)
        self.confirmed = 0


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = World()
    # the CLI configures logging: keep the process-wide levels as pytest left them
    levels = {name: logging.getLogger(name).level for name in _VERBOSE_PACKAGES}

    async def solve():
        w.solves += 1
        if w.solve_error is not None:
            raise w.solve_error
        return {"proxy": {"server": "http://proxy.example:8080"},
                "user_agent": "SolverUA/1.0",
                "cookies": [{"name": "_px3", "value": "tok", "domain": ".roblox.com", "path": "/"}]}

    async def find_available(validator, max_attempts=20):
        return SimpleNamespace(username="cli_test_user", usable=True)

    async def is_logged_in(session):
        w.confirmed += 1
        return w.signed_in_as

    monkeypatch.setattr("app.driver.check_os_input", lambda: (1280, 1024))
    monkeypatch.setattr("app.driver.OSFormDriver", lambda page: w.driver)
    monkeypatch.setattr("app.px.solve_signup_clearance", solve)
    monkeypatch.setattr("roblox.username.find_available", find_available)
    monkeypatch.setattr("browser.manager.BrowserManager", FakeBrowserManager)
    monkeypatch.setattr("roblox.auth.is_logged_in", is_logged_in)

    w.db = str(tmp_path / "app.db")
    yield w
    for name, level in levels.items():
        logging.getLogger(name).setLevel(level)


def run_cli(w, *argv):
    return cli.main(["workflow", *argv, "--db", w.db])


def stores(w):
    conn = connect(w.db)
    return conn, RegistrationStore(conn), AccountStore(conn)


def test_dry_run_fills_the_form_and_spends_nothing(world, capsys):
    assert run_cli(world, "run", "signup", "--dry-run") == 0

    assert world.driver.submit_count == 0          # Sign Up is never clicked
    assert world.solves == 0                       # no captcha spend
    assert FakeBrowserManager.last.session.session_kwargs == {}   # no proxy traffic
    conn, _, accounts = stores(world)
    assert accounts.list() == []                   # no account recorded
    # the run is named as a rehearsal so `workflow status` cannot mistake it
    assert asyncio.run(WorkflowRunStore(conn).get_run(1))["name"] == "signup (dry-run)"
    conn.close()
    assert "dry-run" in capsys.readouterr().out


def test_real_run_uses_the_precleared_session_and_records_the_account(world, capsys):
    assert run_cli(world, "run", "signup") == 0

    assert world.solves == 1
    session = FakeBrowserManager.last.session
    # the browser runs through the solver's proxy + user agent and carries
    # its clearance cookies: anything else invalidates the solve
    assert session.session_kwargs == {"proxy": {"server": "http://proxy.example:8080"},
                                      "user_agent": "SolverUA/1.0"}
    assert [c["name"] for c in session.cookies_added] == ["_px3"]
    assert world.driver.submit_count == 1

    conn, _, accounts = stores(world)
    account = accounts.get(world.driver.username)
    conn.close()
    assert account is not None and account["status"] == "created"
    assert account["password"] == world.driver.password
    # the result is confirmed against Roblox's API, not assumed
    assert world.confirmed == 1
    out = capsys.readouterr().out
    assert "verified: session is signed in as someone" in out
    # the log says what the site's scripts see: identity mismatch and the
    # automation flag are the first things to compare when a run is challenged
    assert ("browser as the site sees it: UA='SolverUA/1.0' platform='Linux x86_64' "
            "webdriver=True screen=1280x1024 view=1280x720 window=1280x807") in out


def test_press_and_hold_parks_the_run_with_exit_code_2(world, capsys):
    world.driver.outcome = "challenge"
    assert run_cli(world, "run", "signup") == 2

    conn, _, accounts = stores(world)
    assert accounts.list() == []
    conn.close()
    assert world.confirmed == 0
    assert world.driver.shots == ["signup_workflow_blocked.png"]
    out = capsys.readouterr().out
    assert "workflow status: blocked" in out
    # the stopping step and its reason are printed, not buried in the store
    assert "[workflow] step human_verification: press-and-hold requires" in out


def test_inline_error_fails_with_exit_code_1(world, capsys):
    world.driver.outcome = "error"
    assert run_cli(world, "run", "signup") == 1

    conn, _, accounts = stores(world)
    assert accounts.list() == []
    conn.close()
    out = capsys.readouterr().out
    assert "already in use" in out


def test_step_summary_is_one_line_and_says_what_the_display_is(world, capsys):
    """Playwright errors carry a long call log: the engine logs all of it,
    the summary repeats only the first line."""
    world.driver.outcome = "error"
    world.driver.errors = ["Username is already in use\nCall log:\n  - waiting for locator"]
    assert run_cli(world, "run", "signup") == 1

    out = capsys.readouterr().out
    assert "[workflow] OS input ready: display 1280x1024, clipboard ok" in out
    assert ("[workflow] step human_verification: Username is already in use\n"
            in out)
    assert "Call log" not in out


def test_unconfirmed_session_is_reported_not_assumed(world, capsys):
    world.signed_in_as = None
    assert run_cli(world, "run", "signup") == 0

    out = capsys.readouterr().out
    assert "verified: session is signed in" not in out
    assert "could not confirm the session" in out


def test_preflight_failure_stops_before_any_spend(world, monkeypatch, capsys):
    def no_display():
        raise RuntimeError("pyautogui cannot control a display here (no X server)")

    monkeypatch.setattr("app.driver.check_os_input", no_display)
    assert run_cli(world, "run", "signup") == 1

    assert world.solves == 0
    conn, registrations, accounts = stores(world)
    assert registrations.list_active() == [] and accounts.list() == []
    conn.close()
    assert "preflight failed" in capsys.readouterr().err


def test_failed_captcha_solve_stops_before_any_signup_attempt(world, capsys):
    """Without clearance the form would load from this machine's own IP -
    the one thing the proxy was configured to prevent."""
    from app.px import ClearanceUnavailableError

    world.solve_error = ClearanceUnavailableError("PerimeterX solve failed (HTTP Error 502)")
    assert run_cli(world, "run", "signup") == 1

    assert world.driver.open_count == 0                 # the form was never loaded
    assert world.driver.submit_count == 0
    conn, _, accounts = stores(world)
    run, recorded = asyncio.run(WorkflowRunStore(conn).get_run(1)), accounts.list()
    conn.close()
    assert recorded == []
    assert run["status"] == "failed" and "502" in run["blocked_reason"]
    err = capsys.readouterr().err
    assert "stopping before any signup attempt" in err and "own IP" in err


def test_signup_command_also_stops_when_the_solve_fails(world, capsys):
    from app.px import ClearanceUnavailableError

    world.solve_error = ClearanceUnavailableError("PerimeterX solve failed (timeout)")
    assert cli.main(["signup", "--db", world.db]) == 1

    assert world.driver.open_count == 0
    conn, registrations, accounts = stores(world)
    record, recorded = registrations.get(1), accounts.list()
    conn.close()
    assert recorded == []
    assert record["state"] == "failed" and "pre-solve failed" in record["error"]
    assert "stopping before any signup attempt" in capsys.readouterr().err


def test_resume_reruns_the_whole_flow_with_the_same_identity(world, capsys):
    """The parked browser is gone, so a resume reloads and refills the form
    (same username/password) - it never 'continues' on a blank tab."""
    world.driver.outcome = "challenge"
    assert run_cli(world, "run", "signup") == 2
    first_username, first_password = world.driver.username, world.driver.password

    world.driver.outcome = "submitted"
    assert run_cli(world, "resume", "1") == 0

    assert world.driver.open_count == 2        # the form was loaded again
    assert world.driver.submit_count == 2       # ... and submitted again
    assert world.driver.hold_waits == 0
    conn, registrations, accounts = stores(world)
    account = accounts.get(first_username)
    registration = registrations.get(1)
    conn.close()
    assert world.driver.password == first_password == registration["password"]
    assert account["password"] == first_password
    assert "workflow status: completed" in capsys.readouterr().out


def test_resume_waits_for_a_human_hold_then_continues(world, capsys):
    world.driver.outcome = "challenge"
    assert run_cli(world, "run", "signup") == 2

    # someone is at the keyboard this time: the hold gets done
    world.driver.hold_clears = True
    assert run_cli(world, "resume", "1", "--hold-timeout", "5") == 0

    assert world.driver.hold_waits == 1
    assert world.driver.submit_count == 2       # one per attempt, never two in a run
    conn, _, accounts = stores(world)
    assert accounts.get(world.driver.username)["status"] == "created"
    conn.close()
    assert "YOUR TURN" in capsys.readouterr().out


def test_resume_parks_again_when_nobody_does_the_hold(world, capsys):
    world.driver.outcome = "challenge"
    assert run_cli(world, "run", "signup") == 2

    assert run_cli(world, "resume", "1", "--hold-timeout", "0.01") == 2

    assert world.driver.hold_waits == 1
    conn, _, accounts = stores(world)
    assert accounts.list() == []               # nothing recorded on a parked run
    conn.close()
    assert "workflow status: blocked" in capsys.readouterr().out


# -- `workflow run signup --profile NAME`: the run keeps a browser profile -----------


def profiles_root(tmp_path, monkeypatch) -> str:
    root = tmp_path / "profiles"
    monkeypatch.setenv("TOOLINTHEWORKS_PROFILES", str(root))
    return str(root)


def test_run_in_a_profile_opens_that_profile_and_records_it(world, tmp_path, monkeypatch):
    from browser.profiles import ProfileStore

    root = profiles_root(tmp_path, monkeypatch)
    with ProfileStore() as profiles:
        profiles.create("main")

    assert run_cli(world, "run", "signup", "--profile", "main") == 0

    manager = FakeBrowserManager.last
    assert manager.shared is False                 # no second, shared browser
    # the profile's browser is launched with the solver's proxy and user agent
    assert manager.persistent_opens == [(
        str(tmp_path / "profiles" / "main"),
        {"proxy": {"server": "http://proxy.example:8080"}, "user_agent": "SolverUA/1.0"})]
    assert world.driver.submit_count == 1
    with ProfileStore() as profiles:
        saved, events = profiles.get("main"), profiles.events("main")
    assert (saved.opens, saved.visits) == (1, 0)   # opened for a workflow, not a visit
    assert [(e["kind"], e["detail"]) for e in events] == [("create", ""), ("open", "workflow")]
    assert root in saved.path


def test_unknown_profile_stops_before_any_spend(world, tmp_path, monkeypatch, capsys):
    profiles_root(tmp_path, monkeypatch)

    assert run_cli(world, "run", "signup", "--profile", "ghost") == 1

    assert world.solves == 0 and world.driver.open_count == 0
    out = capsys.readouterr().out
    assert "Unknown profile 'ghost'" in out
    assert "fleet sessions create ghost" in out


def test_resume_in_a_profile_opens_the_same_profile(world, tmp_path, monkeypatch):
    from browser.profiles import ProfileStore

    root = profiles_root(tmp_path, monkeypatch)
    with ProfileStore() as profiles:
        profiles.create("main")
    world.driver.outcome = "challenge"
    assert run_cli(world, "run", "signup", "--profile", "main") == 2

    world.driver.outcome = "submitted"
    assert run_cli(world, "resume", "1", "--profile", "main") == 0

    assert [path for path, _ in FakeBrowserManager.last.persistent_opens] == [
        str(tmp_path / "profiles" / "main")]
    with ProfileStore() as profiles:
        assert profiles.get("main").opens == 2   # one per attempt, both recorded

def test_a_test_profile_is_refused_by_live_workflows(world, tmp_path, monkeypatch, capsys):
    from browser.profiles import ProfileStore

    profiles_root(tmp_path, monkeypatch)
    with ProfileStore() as profiles:
        profiles.create("lab", kind="test")

    assert run_cli(world, "run", "signup", "--profile", "lab") == 1

    assert world.solves == 0 and world.driver.open_count == 0
    assert "is a test profile" in capsys.readouterr().out


def test_the_workflow_claims_the_profile_and_lets_go_of_it(world, tmp_path, monkeypatch):
    from browser.locks import FileLock
    from browser.profiles import ProfileStore

    profiles_root(tmp_path, monkeypatch)
    with ProfileStore() as profiles:
        profiles.create("main")
        lock_path = profiles.lock_path("main")

    assert run_cli(world, "run", "signup", "--profile", "main") == 0

    assert lock_path.exists()
    lock = FileLock(lock_path)
    lock.acquire()                                       # free: the run released its claim
    lock.release()


# -- `python -m app signup` (the same flow through RegistrationWorkflow) -------


def test_signup_command_dry_run_costs_nothing(world, capsys):
    assert cli.main(["signup", "--dry-run", "--db", world.db]) == 0

    assert world.driver.submit_count == 0
    assert world.solves == 0
    conn, _, accounts = stores(world)
    assert accounts.list() == []
    conn.close()
    assert "dry-run" in capsys.readouterr().out


def test_signup_command_reports_press_and_hold_with_exit_code_2(world, capsys):
    world.driver.outcome = "challenge"
    assert cli.main(["signup", "--db", world.db, "--hold-timeout", "0.05"]) == 2

    conn, registrations, _ = stores(world)
    record = registrations.get(1)
    conn.close()
    assert record["state"] == "failed"
    assert "hold not completed" in record["error"]
    assert "YOUR TURN" in capsys.readouterr().out
