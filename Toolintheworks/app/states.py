"""Registration lifecycle states.

A registration moves forward through the states below. Any step can fail:
the state becomes ``failed`` and ``error`` records the reason.

    created -> form_filled -> holding -> hold_cleared -> completed
                                   |
                                  failed (error recorded)
Email verification extends the flow after completion:
    completed -> email_pending -> email_verified
"""

from dataclasses import dataclass

CREATED = "created"
FORM_FILLED = "form_filled"
HOLDING = "holding"                # human press-and-hold in progress
HOLD_CLEARED = "hold_cleared"
COMPLETED = "completed"
FAILED = "failed"
EMAIL_PENDING = "email_pending"
EMAIL_VERIFIED = "email_verified"

ALL_STATES = (
    CREATED, FORM_FILLED, HOLDING, HOLD_CLEARED, COMPLETED, FAILED,
    EMAIL_PENDING, EMAIL_VERIFIED,
)

# forward transitions only (FAILED is terminal; retries start a NEW
# registration record). Intermediate states may be SKIPPED when a step
# doesn't occur (e.g. trusted sessions submit with no challenge):
# form_filled -> completed directly is legal.
FORWARD = {
    CREATED: {FORM_FILLED, HOLDING, HOLD_CLEARED, COMPLETED, FAILED},
    FORM_FILLED: {HOLDING, HOLD_CLEARED, COMPLETED, FAILED},
    HOLDING: {HOLD_CLEARED, FAILED},
    HOLD_CLEARED: {COMPLETED, FAILED},
    COMPLETED: {EMAIL_PENDING},
    EMAIL_PENDING: {EMAIL_VERIFIED, FAILED},
    EMAIL_VERIFIED: set(),
    FAILED: set(),
}


@dataclass(frozen=True)
class StateChange:
    state: str
    at: float
    note: str = ""


def validate_transition(current: str, new: str) -> str | None:
    """Return an error string when the transition is illegal, else None."""
    if current == new:
        return None  # idempotent re-set of the same state is allowed
    allowed = FORWARD.get(current, set())
    if new not in allowed:
        return f"illegal transition {current!r} -> {new!r}"
    return None
