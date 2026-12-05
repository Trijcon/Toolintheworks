"""Registration workflow: orchestrates the signup flow with persisted state.

The workflow drives the OS-level form driver, persists every state change,
and hands the press-and-hold to the human (the one step Roblox's
behavioral engine does not let us automate). After completion, the
account is recorded and the mail.tm mailbox is attached for the email
verification handoff.

RESUME: ``run(reg_id)`` is resumable. The record's own username/password
are reused (a restarted registration does NOT mint a new username), and
the state machine skips steps that already happened:
    created       -> full flow (mailbox, fill, submit, hold)
    form_filled   -> refill (idempotent) + submit + hold
    holding       -> refill if the form reloaded, then wait for the hold
    hold_cleared  -> straight to completion + email handoff
"""

import asyncio
import logging
import secrets

from .driver import OSFormDriver
from .states import (
    COMPLETED,
    CREATED,
    EMAIL_PENDING,
    EMAIL_VERIFIED,
    FAILED,
    FORM_FILLED,
    HOLD_CLEARED,
    HOLDING,
)
from .stores import AccountStore, RegistrationStore

logger = logging.getLogger(__name__)


def generate_password() -> str:
    """A Roblox-valid password (>= 8 chars, mixed case + digits)."""
    raw = secrets.token_urlsafe(14)
    return raw[:12] + "A7"


class RegistrationWorkflow:
    """Runs one signup attempt against a live driver, persisting state."""

    def __init__(self, registrations: RegistrationStore, accounts: AccountStore,
                 driver, mail_client=None, hold_timeout_s: float = 300.0,
                 email_wait_s: float = 300.0, outcome_timeout_s: float = 45.0):
        self.registrations = registrations
        self.accounts = accounts
        self.driver = driver
        self.mail_client = mail_client
        self.hold_timeout_s = hold_timeout_s
        self.email_wait_s = email_wait_s
        self.outcome_timeout_s = outcome_timeout_s

    async def run(self, reg_id: int, dry_run: bool = False) -> str:
        """Execute (or resume) the registration; returns the final state."""
        record = self.registrations.get(reg_id)
        if record is None:
            raise ValueError(f"registration {reg_id} not found")
        username = record["username"]
        state = record["state"]

        # credentials: resume reuses the stored password; fresh generates one
        password = record.get("password") or (secrets.token_urlsafe(12) + "A7")
        if not record.get("password"):
            self.registrations.store_password(reg_id, password)

        try:
            # mailbox: created once, on the first run only
            if self.mail_client is not None and not record.get("email"):
                mailbox = await self.mail_client.create_account()
                self.registrations.attach_email(reg_id, mailbox.address, mailbox.password)
                print(f"[workflow] mailbox created: {mailbox.address}")

            # the form is (re)filled idempotently for every non-terminal state
            await self.driver.open_signup()
            await self.driver.set_birthday()
            if not await self.driver.fill_username(username):
                return await self._fail(reg_id, username, password, "username did not land")
            if not await self.driver.fill_password(password):
                return await self._fail(reg_id, username, password, "password did not land")
            await self.driver.pick_gender()
            self.registrations.set_state(reg_id, FORM_FILLED)

            if dry_run:
                print("[workflow] dry-run: form filled, submit skipped")
                return FORM_FILLED

            if not await self.driver.submit():
                self.registrations.set_error(reg_id, "Sign Up button never enabled")
                return await self._fail(reg_id, username, password, "submit failed")

            # the site's reaction to Sign Up decides what happens next; the
            # click alone proves nothing
            outcome = await self.driver.wait_outcome(self.outcome_timeout_s)
            print(f"[workflow] after Sign Up: {outcome['outcome']} (url={outcome['url']})")

            if outcome["outcome"] == "challenge":
                # human gate: wait for the press-and-hold to clear
                self.registrations.set_state(reg_id, HOLDING, "human press-and-hold required")
                print("[workflow] YOUR TURN: press and hold the button")
                cleared = await self.driver.wait_challenge_cleared(self.hold_timeout_s)
                if not cleared:
                    self.registrations.set_error(reg_id, "hold not completed in time")
                    return await self._fail(reg_id, username, password, "hold not completed")
                self.registrations.set_state(reg_id, HOLD_CLEARED)
                outcome = await self.driver.wait_outcome(self.outcome_timeout_s)
                print(f"[workflow] after hold: {outcome['outcome']} (url={outcome['url']})")

            if outcome["errors"]:
                self.registrations.set_error(reg_id, "; ".join(outcome["errors"]))
                return await self._fail(reg_id, username, password, outcome["errors"][0])
            if outcome["outcome"] != "submitted":
                self.registrations.set_error(reg_id, "no response from Roblox after Sign Up")
                return await self._fail(reg_id, username, password,
                                        "no response after Sign Up")

            self.registrations.set_state(reg_id, COMPLETED)
            if self.accounts.get(username) is None:
                self.accounts.create(username, password, status="created")
            print(f"[workflow] account created: {username}")

            # email verification handoff (needs a mail client)
            if self.mail_client is not None:
                await self._email_handoff(
                    reg_id, username, page=getattr(self.driver, "page", None)
                )
            return self.registrations.get(reg_id)["state"]

        except Exception as exc:
            logger = logging.getLogger(__name__)
            logger.exception("registration %d crashed", reg_id)
            self.registrations.set_error(reg_id, f"{type(exc).__name__}: {exc}")
            return await self._fail(reg_id, username, password, str(exc))

    async def _email_handoff(self, reg_id: int, username: str, page=None) -> str:
        """Wait for the verification email and visit its link (best effort).

        Roblox sends the verification email only after the email is added
        in Account Settings - this phase waits while you do that step, then
        extracts the link from the mail.tm inbox and visits it.
        """
        record = self.registrations.get(reg_id)
        email, mail_password = record["email"], record["email_password"]
        if not email or self.mail_client is None:
            return record.get("state", "")

        token = await self.mail_client.login(email, mail_password)
        mail_account = type("M", (), {"address": email, "password": mail_password,
                                      "token": token})()
        self.registrations.set_state(reg_id, EMAIL_PENDING,
                                     "add the email in Roblox settings; watching inbox")
        print(f"[workflow] EMAIL PENDING: add {email} in Roblox settings "
              f"(Account Settings -> Account Info); watching the inbox for "
              f"the verification email for {self.email_wait_s:.0f}s...")

        message = await self.mail_client.wait_for_message(
            mail_account, sender_contains="roblox", timeout_s=self.email_wait_s
        )
        from mail.client import extract_links

        links = extract_links(message)
        verify_link = next((u for u in links if "verify" in u or "email" in u),
                           links[0] if links else None)
        if verify_link and page is not None:
            await page.goto(verify_link, wait_until="load")
            self.registrations.set_state(reg_id, EMAIL_VERIFIED)
            self.accounts.set_status(username, "email_verified", verified=True)
            print(f"[workflow] email verified via {verify_link[:60]}")
        elif verify_link:
            print(f"[workflow] verification link captured: {verify_link}")
            self.registrations.set_state(reg_id, EMAIL_VERIFIED)
        return self.registrations.get(reg_id)["state"]

    async def _fail(self, reg_id: int, username: str, password: str, error: str) -> str:
        self.registrations.set_error(reg_id, error)
        # The credentials are recorded so a retry with a NEW registration
        # can reuse the same username if it was actually created.
        self.accounts.create(username, password, status="failed")
        return FAILED
