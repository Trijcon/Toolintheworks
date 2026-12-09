"""Standalone client-side session aging, a test build before server-side

server-side feautres not implemented yet (must be done soon, afterwards Standalone will no longer be needed.

import time
from dataclasses import dataclass

from .exceptions import ClockNotAuthorizedError
from .profiles import TEST, aged_cookies, load_state, restore, snapshot, write_state

DIMENSIONS = ("cookies", "storage", "record")
MAX_DAYS = 36500.0


@dataclass
class AgingPlan:
    """A synthetic client-side age: ``days`` applied to the chosen
    dimensions (default: all of them)."""

    days: float
    dimensions: tuple = DIMENSIONS

    def __post_init__(self):
        if isinstance(self.days, bool) or not isinstance(self.days, (int, float)):
            raise ValueError(f"days must be a number, got {self.days!r}")
        if not (0 <= self.days <= MAX_DAYS):
            raise ValueError(f"days must be between 0 and {MAX_DAYS:.0f}, got {self.days}")
        unknown = sorted(set(self.dimensions) - set(DIMENSIONS))
        if unknown:
            raise ValueError(f"Unknown aging dimension(s): {', '.join(unknown)}.")
        if not self.dimensions:
            raise ValueError("Give at least one aging dimension.")

    @property
    def delta(self):
        from datetime import timedelta

        return timedelta(days=self.days)

    def describe(self) -> str:
        return (f"simulated +{self.days:g}d "
                f"({', '.join(self.dimensions)})")


async def apply_session_age(store, name: str, plan: AgingPlan, *,
                            headless: bool = True) -> dict:
    """Move ``name``'s client-side records to ``plan.days`` ago.

    Uses the profile's newest snapshot as the base state (taking one
    first if the profile has none), so the operation composes with the
    existing snapshot architecture. Returns a report that separates the
    simulated age from the real elapsed time of the operation.
    """
    profile = store.get(name)
    if profile.kind != TEST:
        raise ClockNotAuthorizedError(
            f"Client-side session aging is limited to test profiles, and "
            f"{name!r} is a live one."
        )

    started = time.time()
    target_started = started - plan.days * 86400
    report = {
        "profile": name, "days": plan.days,
        "dimensions": list(plan.dimensions),
        "simulated_client_side_age_days": plan.days,
        "server_history": "untouched",
    }

    snap = store.latest_snapshot(name)
    if snap is None:
        snap = await snapshot(store, name, headless=headless)
    state, _note = load_state(snap["path"])

    if "cookies" in plan.dimensions:
        kept, expired = aged_cookies(state["cookies"], plan.delta)
        state["cookies"] = kept
        report["cookies_kept"] = len(kept)
        report["cookies_expired"] = expired

    if "storage" in plan.dimensions:
        first_seen_ms = str(int(target_started * 1000))
        for origin in state["origins"]:
            items = {item["name"]: item
                     for item in origin.setdefault("localStorage", [])}
            items["tw_first_seen"] = {"name": "tw_first_seen",
                                      "value": first_seen_ms}
            items["tw_token"] = {"name": "tw_token",
                                 "value": f"issued-at-{first_seen_ms}"}
            items.setdefault("tw_visits", {"name": "tw_visits", "value": "5"})
            origin["localStorage"] = list(items.values())
        report["origins_seeded"] = len(state["origins"])

    aged_path = store.root / f"{name}-aged-state.json"
    write_state(aged_path, state, {
        "session_started_at": (target_started if "record" in plan.dimensions
                               else time.time()),
        "profile": name,
        "synthetic_age_days": plan.days,
    })
    restore_started = time.time()
    await restore(store, name, aged_path, headless=headless)
    if "record" not in plan.dimensions:
        store.set_created_at(name, time.time())   # keep the tool record real

    report["actual_elapsed_s"] = round(time.time() - started, 2)
    report["state_path"] = str(aged_path)
    store.event(name, "age",
                f"{plan.describe()}; cookies kept "
                f"{report.get('cookies_kept', 'n/a')}, expired "
                f"{report.get('cookies_expired', 'n/a')}; applied in "
                f"{report['actual_elapsed_s']}s (client-side only; server "
                "history untouched)")
    return report
