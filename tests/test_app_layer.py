"""Tests for the application layer: stores, states, workflow (fake driver)."""

import asyncio
import json

import pytest

from app.database import connect
from app.states import validate_transition
from app.stores import AccountStore, RegistrationStore, SettingsStore
from app.workflow import RegistrationWorkflow


@pytest.fixture
def conn(tmp_path):
    c = connect(str(tmp_path / "app.db"))
    yield c
    c.close()


@pytest.fixture
def accounts(conn):
    return AccountStore(conn)


@pytest.fixture
def registrations(conn):
    return RegistrationStore(conn)


@pytest.fixture
def settings(conn):
    return SettingsStore(conn)


# -- state machine ----------------------------------------------------------


def test_legal_transitions_pass():
    assert validate_transition("created", "form_filled") is None
    assert validate_transition("form_filled", "holding") is None
    assert validate_transition("holding", "hold_cleared") is None
    assert validate_transition("hold_cleared", "completed") is None
    assert validate_transition("completed", "email_pending") is None
    assert validate_transition("email_pending", "email_verified") is None


def test_illegal_transitions_refused():
    assert validate_transition("email_verified", "created") is not None
    assert validate_transition("failed", "form_filled") is not None  # terminal
    assert validate_transition("holding", "email_pending") is not None  # wrong branch


def test_challenge_is_optional_forward_skip():
    # trusted sessions submit with no challenge: form_filled -> completed
    assert validate_transition("form_filled", "completed") is None


# -- account store ----------------------------------------------------------


def test_account_create_get_list(accounts):
    accounts.create("user1", "pw1", email="a@mail.tm", email_password="mpw")
    row = accounts.get("user1")
    assert row["username"] == "user1"
    assert row["password"] == "pw1"
    assert row["email"] == "a@mail.tm"
    assert len(accounts.list()) == 1


def test_attach_email(accounts):
    accounts.create("user1", "pw1")
    accounts.attach_email("user1", "x@mail.tm", "mpw")
    row = accounts.get("user1")
    assert row["email"] == "x@mail.tm"


def test_set_status_verified_records_timestamp(accounts):
    accounts.create("user1", "pw1")
    accounts.set_status("user1", "verified", verified=True)
    row = accounts.get("user1")
    assert row["status"] == "verified"
    assert row["verified_at"] is not None


def test_export_masks_passwords_by_default(accounts):
    accounts.create("user1", "super_secret_pw", email="a@mail.tm",
                    email_password="mail_secret")
    data = json.loads(accounts.export_json(include_secrets=False))
    assert data[0]["password"] == "***"
    assert data[0]["email_password"] == "***"
    assert "super_secret_pw" not in accounts.export_csv()

    data_open = json.loads(accounts.export_json(include_secrets=True))
    assert data_open[0]["password"] == "super_secret_pw"


# -- registration store -----------------------------------------------------


def test_registration_state_transitions_validated(registrations):
    reg_id = registrations.create("user1")
    assert registrations.set_state(reg_id, "form_filled") is True
    with pytest.raises(ValueError, match="illegal transition"):
        registrations.set_state(reg_id, "email_pending")  # wrong branch
    record = registrations.get(reg_id)
    assert record["state"] == "form_filled"


def test_registration_history_is_recorded(registrations):
    reg_id = registrations.create("user1")
    registrations.set_state(reg_id, "form_filled")
    registrations.set_state(reg_id, "holding", note="human press-and-hold")
    history = registrations.get(reg_id)["history"]
    assert [h["state"] for h in history] == ["created", "form_filled", "holding"]
    assert history[-1]["note"] == "human press-and-hold"


def test_set_error_marks_failed(registrations):
    reg_id = registrations.create("user1")
    registrations.set_state(reg_id, "form_filled")
    registrations.set_error(reg_id, "hold not completed")
    record = registrations.get(reg_id)
    assert record["state"] == "failed"
    assert record["error"] == "hold not completed"


def test_list_active_excludes_terminal(registrations):
    r1 = registrations.create("u1")
    r2 = registrations.create("u2")
    registrations.set_state(r2, "form_filled")
    registrations.set_state(r2, "holding")
    registrations.set_state(r2, "hold_cleared")
    registrations.set_state(r2, "completed")
    active = registrations.list_active()
    assert len(active) == 1 and active[0]["id"] == r1


def test_attach_email(registrations):
    reg_id = registrations.create("u1")
    registrations.attach_email(reg_id, "x@mail.tm", "mpw")
    assert registrations.get(reg_id)["email"] == "x@mail.tm"


# -- settings store ---------------------------------------------------------


def test_settings_set_get_roundtrip(settings):
    settings.set("default_browser", "chromium")
    assert settings.get("default_browser") == "chromium"
    assert settings.get("missing", "fallback") == "fallback"


def test_settings_all(settings):
    settings.set("a", "1")
    settings.set("b", "2")
    assert settings.all() == {"a": "1", "b": "2"}


# -- workflow (fake driver) --------------------------------------------------


class FakeDriver:
    """Drives the workflow without a browser. Simulates the page's reaction
    to Sign Up: a press-and-hold, navigation away, inline errors, or - with
    ``reacts=False`` - nothing at all."""

    SIGNUP_URL = "https://www.roblox.com/createaccount"

    def __init__(self, challenge_after_submit=True, clears=True, errors=None,
                 reacts=True):
        self.challenge_after_submit = challenge_after_submit
        self.clears = clears
        self.errors = errors or []
        self.reacts = reacts
        self.url = self.SIGNUP_URL
        self.username = None
        self.password = None
        self._challenge_shown = False

        class FakePage:
            async def goto(self, url, wait_until="load"):
                pass

        self.page = FakePage()

    def _leave_form_if_accepted(self):
        """Roblox navigates away only when it accepts the signup."""
        if self.reacts and not self.errors:
            self.url = "https://www.roblox.com/"

    async def open_signup(self, goto=None):
        return None

    async def set_birthday(self):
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
        if self.challenge_after_submit:
            self._challenge_shown = True
        else:
            self._leave_form_if_accepted()
        return True

    async def challenge_present(self):
        return self._challenge_shown

    async def wait_challenge_cleared(self, timeout_s=300):
        if self.clears:
            self._challenge_shown = False
            self._leave_form_if_accepted()
            return True
        return False

    async def wait_outcome(self, timeout_s=45.0):
        if self.url != self.SIGNUP_URL:
            outcome, errors = "submitted", []
        elif self._challenge_shown:
            outcome, errors = "challenge", []
        elif self.errors:
            outcome, errors = "error", list(self.errors)
        else:
            outcome, errors = "unknown", []
        return {"outcome": outcome, "url": self.url, "errors": errors}

    async def form_errors(self):
        return self.errors


class FakeMail:
    async def create_account(self):
        class M:
            address = "gen@mail.tm"
            password = "mailpw"
            token = "mail-token"

        return M()

    async def login(self, address, password):
        return "mail-token"

    async def wait_for_message(self, account, sender_contains=None, timeout_s=300):
        return {
            "text": "verify https://www.roblox.com/accountsettings/verify?ticket=abc",
            "html": [],
        }


def test_workflow_happy_path_completes(tmp_path):
    conn = connect(str(tmp_path / "app.db"))
    registrations = RegistrationStore(conn)
    accounts = AccountStore(conn)
    reg_id = registrations.create("user1")

    driver = FakeDriver(challenge_after_submit=True, clears=True)
    workflow = RegistrationWorkflow(registrations, accounts, driver,
                                    mail_client=FakeMail())
    final = asyncio.run(workflow.run(reg_id))

    # full flow: signup -> hold cleared -> email handoff verified
    assert final == "email_verified"
    record = registrations.get(reg_id)
    assert record["state"] == "email_verified"
    assert record["email"] == "gen@mail.tm"
    states = [h["state"] for h in record["history"]]
    assert states[-1] == "email_verified"
    account = accounts.get("user1")
    assert account is not None and account["password"]
    assert account["status"] == "email_verified"
    conn.close()


def test_workflow_dry_run_stops_before_submit(tmp_path):
    conn = connect(str(tmp_path / "app.db"))
    registrations = RegistrationStore(conn)
    accounts = AccountStore(conn)
    reg_id = registrations.create("user1")

    driver = FakeDriver()
    workflow = RegistrationWorkflow(registrations, accounts, driver)
    final = asyncio.run(workflow.run(reg_id, dry_run=True))

    assert final == "form_filled"
    assert accounts.list() == []  # no account created on dry-run
    conn.close()


def test_workflow_hold_timeout_fails(tmp_path):
    conn = connect(str(tmp_path / "app.db"))
    registrations = RegistrationStore(conn)
    accounts = AccountStore(conn)
    reg_id = registrations.create("user1")

    driver = FakeDriver(challenge_after_submit=True, clears=False)
    workflow = RegistrationWorkflow(registrations, accounts, driver,
                                    hold_timeout_s=0.3)
    final = asyncio.run(workflow.run(reg_id))

    assert final == "failed"
    record = registrations.get(reg_id)
    assert record["state"] == "failed"
    assert "hold not completed" in record["error"]
    # credentials recorded so a retry can reuse the username
    assert accounts.get("user1") is not None
    conn.close()


def test_workflow_resume_reuses_record_credentials(tmp_path):
    """A restarted registration reuses the SAME username/password and
    continues - it does not mint a new identity."""
    conn = connect(str(tmp_path / "app.db"))
    registrations = RegistrationStore(conn)
    accounts = AccountStore(conn)
    # a registration that already reached form_filled, with stored creds
    reg_id = registrations.create("original_user", password="stored_pw",
                                  state="form_filled")

    class RecordingDriver(FakeDriver):
        async def fill_username(self, username):
            self.username = username
            return True

    driver = RecordingDriver(challenge_after_submit=True, clears=True)
    workflow = RegistrationWorkflow(registrations, accounts, driver)
    final = asyncio.run(workflow.run(reg_id))

    assert final == "completed"
    assert driver.username == "original_user"   # NOT a fresh generated name
    assert driver.password == "stored_pw"       # reused stored credentials
    # no duplicate registration was created
    assert len(registrations.list_active()) == 0
    conn.close()


def test_workflow_email_handoff_verifies(tmp_path):
    conn = connect(str(tmp_path / "app.db"))
    registrations = RegistrationStore(conn)
    accounts = AccountStore(conn)
    reg_id = registrations.create("user1")

    visited = []

    class DriverWithVisit(FakeDriver):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)

            class Page:
                def __init__(self):
                    self.visited = []

                async def goto(self, url, wait_until="load"):
                    self.visited.append(url)

            self.page = Page()

    class FakeMailWithMessage:
        async def create_account(self):
            class M:
                address = "gen@mail.tm"
                password = "mailpw"
                token = "mail-token"

            return M()

        async def login(self, address, password):
            return "mail-token"

        async def wait_for_message(self, account, sender_contains=None, timeout_s=300):
            return {
                "text": "verify https://www.roblox.com/accountsettings/verify?ticket=abc",
                "html": [],
            }

    driver = DriverWithVisit(challenge_after_submit=False)
    workflow = RegistrationWorkflow(
        registrations, accounts, driver,
        mail_client=FakeMailWithMessage(), email_wait_s=5,
    )
    final = asyncio.run(workflow.run(reg_id))

    assert final == "email_verified"
    record = registrations.get(reg_id)
    assert record["state"] == "email_verified"
    assert driver.page.visited  # the verification link was visited in the browser
    assert "roblox.com" in driver.page.visited[0]
    account = accounts.get("user1")
    assert account["status"] == "email_verified"


def test_workflow_email_handoff_without_client_stays_completed(tmp_path):
    conn = connect(str(tmp_path / "app.db"))
    registrations = RegistrationStore(conn)
    accounts = AccountStore(conn)
    reg_id = registrations.create("user1")
    driver = FakeDriver(challenge_after_submit=False)
    workflow = RegistrationWorkflow(registrations, accounts, driver)
    final = asyncio.run(workflow.run(reg_id))
    assert final == "completed"  # no mail client -> handoff skipped
    conn.close()


def test_workflow_form_errors_fail_the_registration(tmp_path):
    conn = connect(str(tmp_path / "app.db"))
    registrations = RegistrationStore(conn)
    accounts = AccountStore(conn)
    reg_id = registrations.create("user1")

    driver = FakeDriver(challenge_after_submit=False,
                        errors=["Username is already in use"])
    workflow = RegistrationWorkflow(registrations, accounts, driver)
    final = asyncio.run(workflow.run(reg_id))

    assert final == "failed"
    record = registrations.get(reg_id)
    assert "already in use" in record["error"]
    conn.close()


def test_workflow_no_reaction_is_a_failure_not_a_success(tmp_path):
    """A page that ignores Sign Up must never be recorded as 'created'."""
    conn = connect(str(tmp_path / "app.db"))
    registrations = RegistrationStore(conn)
    accounts = AccountStore(conn)
    reg_id = registrations.create("user1")

    driver = FakeDriver(challenge_after_submit=False, reacts=False)
    workflow = RegistrationWorkflow(registrations, accounts, driver,
                                    outcome_timeout_s=0.05)
    final = asyncio.run(workflow.run(reg_id))

    assert final == "failed"
    assert "no response" in registrations.get(reg_id)["error"]
    assert accounts.get("user1")["status"] == "failed"
    conn.close()


def test_workflow_error_after_a_cleared_hold_fails(tmp_path):
    conn = connect(str(tmp_path / "app.db"))
    registrations = RegistrationStore(conn)
    accounts = AccountStore(conn)
    reg_id = registrations.create("user1")

    driver = FakeDriver(challenge_after_submit=True, clears=True,
                        errors=["Something went wrong"])
    workflow = RegistrationWorkflow(registrations, accounts, driver)
    final = asyncio.run(workflow.run(reg_id))

    assert final == "failed"
    assert "Something went wrong" in registrations.get(reg_id)["error"]
    conn.close()


# -- CLI exit codes -----------------------------------------------------------


def test_signup_exit_codes():
    from app.cli import _signup_exit_code

    created = {"state": "completed", "error": ""}
    parked = {"state": "failed", "error": "hold not completed in time"}
    rejected = {"state": "failed", "error": "username did not land"}
    filled = {"state": "form_filled", "error": ""}

    assert _signup_exit_code(created, dry_run=False) == 0
    assert _signup_exit_code({"state": "email_verified", "error": ""}, dry_run=False) == 0
    assert _signup_exit_code(parked, dry_run=False) == 2      # press-and-hold
    assert _signup_exit_code(rejected, dry_run=False) == 1
    assert _signup_exit_code(filled, dry_run=True) == 0
    assert _signup_exit_code(filled, dry_run=False) == 1
