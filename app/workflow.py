"""Registration workflow: orchestrates the signup flow with persisted state.

The workflow drives the OS-level form driver, persists every state change,
and hands the press-and-hold to the human (the one step Roblox's
behavioral engine does not let us automate). After completion, the
account is recorded and the mail.tm mailbox is attached for the email
verification handoff.
"""

import asyncio
import logging
import secrets

from .driver import OSFormDriver
from .states import (
    COMPLETED,
    CREATED,
    FAILED,
    FORM_FILLED,
    HOLD_CLEARED,
    HOLDING,
)

logger = logging.getLogger(__name__)


def generate_password() -> str:
    """A Roblox-valid password (>= 8 chars, mixed case + digits)."""
    raw = secrets.token_urlsafe(14)
    return raw[:12] + "A7"


class RegistrationWorkflow:
    """Runs one signup attempt against a live driver, persisting state."""

    def __init__(self, registrations, accounts, driver, mail_client=None,
                 hold_timeout_s: float = 300.0):
        self.registrations = registrations   # RegistrationStore
        self.accounts = accounts             # AccountStore
        self.driver = driver                 # OSFormDriver-compatible
        self.mail_client = mail_client       # MailTmClient-compatible or None
        self.hold_timeout_s = hold_timeout_s

    async def run(self, reg_id: int, dry_run: bool = False) -> str:
        """Execute the registration; returns the final state."""
        record = self.registrations.get(reg_id)
        if record is None:
            raise ValueError(f"registration {reg_id} not found")
        username = record["username"]
        password = secrets.token_urlsafe(12) + "A7"

        try:
            # mailbox handoff (optional): created up-front so the account
            # record and registration carry the email credentials
            if self.mail_client is not None:
                mailbox = await self.mail_client.create_account()
                self.registrations.attach_email(reg_id, mailbox.address, mailbox.password)
                print(f"[workflow] mailbox created: {mailbox.address}")

            await self.driver.open_signup()
            await self.driver.set_birthday()
            if not await self.driver.fill_username(username):
                self.registrations.set_error(reg_id, "username did not land")
                return self._fail(reg_id, username, password, "username did not land")
            if not await self.driver.fill_password(password):
                self.registrations.set_error(reg_id, "password did not land")
                return self._fail(reg_id, username, password, "password did not land")
            await self.driver.pick_gender()
            self.registrations.set_state(reg_id, FORM_FILLED)

            if dry_run:
                print("[workflow] dry-run: form filled, submit skipped")
                return FORM_FILLED

            if not await self.driver.submit():
                self.registrations.set_error(reg_id, "Sign Up button never enabled")
                return self._fail(reg_id, username, password, "submit failed")

            # human gate: wait for the press-and-hold to clear
            if await self.driver.challenge_present():
                self.registrations.set_state(reg_id, HOLDING, "human press-and-hold required")
                print("[workflow] YOUR TURN: press and hold the button")
                cleared = await self.driver.wait_challenge_cleared(self.hold_timeout_s)
                if not cleared:
                    self.registrations.set_error(reg_id, "hold not completed in time")
                    return self._fail(reg_id, username, password, "hold not completed")
                self.registrations.set_state(reg_id, HOLD_CLEARED)

            errors = await self.driver.form_errors()
            if errors:
                self.registrations.set_error(reg_id, "; ".join(errors))
                return self._fail(reg_id, username, password, errors[0])

            self.registrations.set_state(reg_id, COMPLETED)
            self.accounts.create(username, password, status="created")
            print(f"[workflow] account created: {username}")
            return COMPLETED

        except Exception as exc:
            logger = logging.getLogger(__name__)
            logger.exception("registration %d crashed", reg_id)
            self.registrations.set_error(reg_id, f"{type(exc).__name__}: {exc}")
            return self._fail(reg_id, username, password, str(exc))

    def _fail(self, reg_id: int, username: str, password: str, error: str) -> str:
        self.registrations.set_error(reg_id, error)
        # The credentials are recorded so a retry with a NEW registration
        # can reuse the same username if it was actually created.
        self.accounts.create(username, password, status="failed")
        return FAILED
