"""Integration tests: the signup workflow driven by the engine (fake driver).

The fake driver reacts to Sign Up the way the real page does: a
press-and-hold modal, navigation away from the form, inline errors, or -
when the site is dead - nothing at all.
"""

import asyncio

import pytest

from app.database import connect
from app.runs import WorkflowRunStore
from app.signup_flow import build_signup_workflow
from app.stores import AccountStore, RegistrationStore
from fleet.engine import WorkflowEngine

SIGNUP_URL = "https://www.roblox.com/createaccount"
HOME_URL = "https://www.roblox.com/"


@pytest.fixture
def app_db(tmp_path):
    return str(tmp_path / "app.db")


class FakeDriver:
    """Simulates the signup form's reaction; ``reacts=False`` = dead page."""

    def __init__(self, challenge=False, reacts=True, errors=None, click=True):
        self.challenge = challenge
        self.reacts = reacts
        self.errors = errors or []
        self.click = click
        self.url = SIGNUP_URL
        self.hold_cleared = False
        self.submit_count = 0

    async def open_signup(self):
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
        if self.challenge:
            self.hold_cleared = False
        elif self.reacts and not self.errors:
            self.url = HOME_URL       # accepted: Roblox leaves the form
        return self.click

    async def clear_hold(self):
        """A human completed the press-and-hold while the run was parked."""
        self.hold_cleared = True
        self.url = HOME_URL

    async def challenge_present(self):
        return self.challenge and not self.hold_cleared

    async def form_errors(self):
        return list(self.errors)

    async def wait_outcome(self, timeout_s=45.0):
        if self.url != SIGNUP_URL:
            return {"outcome": "submitted", "url": self.url, "errors": []}
        if await self.challenge_present():
            return {"outcome": "challenge", "url": self.url, "errors": []}
        if self.errors:
            return {"outcome": "error", "url": self.url, "errors": list(self.errors)}
        return {"outcome": "unknown", "url": self.url, "errors": []}


class Harness:
    """Stores + engine for signup runs against one driver."""

    def __init__(self, app_db, driver, dry_run=False, max_attempts=3):
        self.conn = connect(app_db)
        self.runs = WorkflowRunStore(self.conn)
        self.registrations = RegistrationStore(self.conn)
        self.accounts = AccountStore(self.conn)
        self.driver = driver
        self.spec = build_signup_workflow(max_attempts=max_attempts, dry_run=dry_run)

    def start(self, username):
        """Create the registration + workflow run; returns the run id."""
        async def run():
            self.reg_id = self.registrations.create(username)
            return await self.runs.create_run("signup", ref_id=self.reg_id)

        self.username = username
        return asyncio.run(run())

    def execute(self, run_id, outcome_timeout_s=45.0):
        """Run (or resume) the workflow; returns (status, run record)."""
        async def run():
            ctx = {"driver": self.driver,
                   "stores": {"registrations": self.registrations,
                              "accounts": self.accounts},
                   "reg_id": self.reg_id,
                   "username": self.username, "password": "TestPassword123",
                   "outcome_timeout_s": outcome_timeout_s}
            status = await WorkflowEngine(self.runs).execute(run_id, self.spec, ctx)
            return status, await self.runs.get_run(run_id)

        return asyncio.run(run())

    def close(self):
        self.conn.close()


def test_signup_workflow_completes_without_challenge(app_db):
    harness = Harness(app_db, FakeDriver())
    try:
        run_id = harness.start("test_user_1")
        status, run = harness.execute(run_id)
        # the account record exists (record_account step ran)
        account = harness.accounts.get("test_user_1")
        registration = harness.registrations.get(run["ref_id"])
    finally:
        harness.close()

    assert status == "completed"
    assert account is not None and account["status"] == "created"
    # the registration lifecycle mirrors completion
    assert registration["state"] == "completed"


def test_signup_workflow_blocks_on_challenge_then_completes(app_db):
    driver = FakeDriver(challenge=True)
    harness = Harness(app_db, driver)
    try:
        run_id = harness.start("block_test_user")
        status1, _ = harness.execute(run_id)
        # a human clears the hold while the run is parked
        asyncio.run(driver.clear_hold())
        status2, _ = harness.execute(run_id)
        recorded = harness.accounts.get("block_test_user") is not None
    finally:
        harness.close()

    assert status1 == "blocked"
    assert status2 == "completed"
    assert recorded
    # the driver submitted exactly once (the hold step parked, not re-submitted)
    assert driver.submit_count == 1


def test_signup_workflow_fails_on_inline_errors(app_db):
    harness = Harness(app_db, FakeDriver(errors=["Username is already in use"]))
    try:
        run_id = harness.start("test_user_1")
        status, run = harness.execute(run_id)
        step_error = run["steps"]["human_verification"]["error"]
        recorded = harness.accounts.get("test_user_1")
    finally:
        harness.close()

    assert status == "failed"
    assert "already in use" in step_error
    assert recorded is None          # a rejected form never records an account


def test_signup_workflow_never_records_an_account_when_nothing_happens(app_db):
    """No reaction to Sign Up is a failure - never 'account created'."""
    harness = Harness(app_db, FakeDriver(reacts=False), max_attempts=1)
    try:
        run_id = harness.start("test_user_1")
        status, run = harness.execute(run_id, outcome_timeout_s=0.0)
        step_error = run["steps"]["human_verification"]["error"]
        recorded = harness.accounts.get("test_user_1")
    finally:
        harness.close()

    assert status == "failed"
    assert "no response" in step_error
    assert recorded is None


def test_signup_workflow_fails_when_the_sign_up_button_never_enables(app_db):
    harness = Harness(app_db, FakeDriver(click=False), max_attempts=1)
    try:
        run_id = harness.start("test_user_1")
        status, run = harness.execute(run_id)
        step_error = run["steps"]["submit"]["error"]
        recorded = harness.accounts.get("test_user_1")
    finally:
        harness.close()

    assert status == "failed"
    assert "never enabled" in step_error
    assert recorded is None


def test_signup_workflow_dry_run_fills_the_form_but_never_submits(app_db):
    driver = FakeDriver()
    harness = Harness(app_db, driver, dry_run=True)
    try:
        run_id = harness.start("test_user_1")
        status, run = harness.execute(run_id)
        accounts = harness.accounts.list()
    finally:
        harness.close()

    assert status == "completed"
    assert driver.submit_count == 0
    assert set(run["steps"]) == {"open_form", "birthday", "username", "password", "gender"}
    assert accounts == []
