"""Session-age experiments: what each clock says about one session at an age.

Everything here runs on the bundled local site with test profiles - the
isolated environment. For one captured session, and for each age, a
copy of it is restored with that age applied to its cookies and opened
with the page's clock moved to that age. Four things that are easy to
confuse are then written down side by side:

- ``browser_simulated``: what scripts in the page compute from the
  page's clock, which the test moved (Playwright's Clock API);
- ``actual_elapsed``: how much time really passed since the session
  began, by the tool's own record;
- ``cookie_expiration``: which cookies are still in the jar by the
  browser's real clock - once when only the page's clock moved, and once
  when the restore moved the cookies' expiries as well;
- ``server_session``: the age the server itself reports, and whether it
  is still the same server session.

The numbers come back as data, so a test can pin every difference.
"""

from datetime import timedelta

from .profiles import (
    TEST,
    ProfileStore,
    restore,
    snapshot,
    visit_profile,
)
from .testsite import LocalTestSite

AGES_DAYS = (1, 7, 30, 90, 365)

BASELINE = "experiment-baseline"


async def run_age_experiment(store: ProfileStore, *, ages=AGES_DAYS, headless: bool = True,
                             say=None) -> dict:
    """Measure one session at each age in ``ages`` (days).

    Creates the test profile ``experiment-baseline`` and one
    ``aged-<n>d`` per age in ``store``, and returns ``{"site", "rows",
    "baseline"}``. The command line passes a temporary store, so nothing
    is left behind.
    """
    say = say or (lambda line: None)
    if not ages:
        raise ValueError("Give at least one age in days.")
    for days in ages:
        if isinstance(days, bool) or not isinstance(days, int) or days < 0:
            raise ValueError(f"Ages are whole numbers of days; got {days!r}.")
    store.create(BASELINE, kind=TEST, renew_after_s=0)

    with LocalTestSite() as site:
        url = site.base_url + "/"
        first = await visit_profile(store, BASELINE, url, headless=headless)
        baseline = await snapshot(store, BASELINE, headless=headless)
        baseline_server = (first["report"] or {}).get("server") or {}

        rows = []
        for days in ages:
            age = timedelta(days=days)
            name = f"aged-{days}d"
            store.create(name, kind=TEST, renew_after_s=0)
            restored = await restore(store, name, baseline["path"], age=age, headless=headless)
            aged = await visit_profile(store, name, url, age=age, headless=headless)
            # the same age with nothing moved but the page's clock
            clocked = await visit_profile(store, BASELINE, url, age=age, headless=headless)
            rows.append(_measure(days, restored, aged, clocked, store.get(name), baseline_server))
            say(f"measured {days}d")

    return {
        "site": url,
        "baseline": {"profile": BASELINE, "snapshot": baseline["path"],
                     "report": first["report"]},
        "rows": rows,
    }


def _measure(days: int, restored: dict, aged: dict, clocked: dict, profile, baseline_server: dict) -> dict:
    page = aged["report"] or {}
    server = page.get("server") or {}
    clocked_page = clocked["report"] or {}
    return {
        "requested_age_days": days,
        # browser-side simulated time: the page's clock, moved by the test
        "browser_simulated": {key: page.get(key) for key in
                              ("age_days", "token", "returning", "visits", "page_now")},
        # actual elapsed time since this session began
        "actual_elapsed_s": round(profile.age().total_seconds(), 3),
        # cookie expiration, by the browser's real clock
        "cookie_expiration": {
            "page_clock_only": {
                "present": [cookie["name"] for cookie in clocked["cookies"]],
                "seconds_to_expiry": {cookie["name"]: cookie["expires_in_s"]
                                      for cookie in clocked["cookies"]},
            },
            # what the aged restore put back: kept cookies, and the ones
            # whose time had run out (the visit may have got new ones since)
            "aged_restore": {
                "kept": restored["cookies"],
                "expired": restored["expired"],
            },
        },
        # server-side session age: the server's own clock, never moved
        "server_session": {
            "age_days": server.get("age_days"),
            "same_session_as_baseline": (
                bool(server.get("first_seen")) and server.get("first_seen") == baseline_server.get("first_seen")),
            "page_clock_only_age_days": clocked_page.get("server", {}).get("age_days")
            if isinstance(clocked_page.get("server"), dict) else None,
        },
    }


def _left(seconds) -> str:
    from .clock import format_duration

    return f"{format_duration(timedelta(seconds=seconds))} left" if seconds is not None else "session cookie"


def _days(value) -> str:
    """A reported age in days; ``?`` when the page reported none."""
    return f"{value:.2f} d" if isinstance(value, (int, float)) else "?"


def _row(row: dict) -> str:
    only = row["cookie_expiration"]["page_clock_only"]
    aged = row["cookie_expiration"]["aged_restore"]
    only_text = f"{len(only['present'])} present"
    if only["seconds_to_expiry"]:
        only_text += f" ({_left(min(only['seconds_to_expiry'].values()))})"
    aged_text = f"{aged['kept']} kept"
    if aged["expired"]:
        aged_text += f", {aged['expired']} expired"
    server = row["server_session"]
    same = "same session" if server["same_session_as_baseline"] else "a new session"
    return (f"  {row['requested_age_days']:>4}d   "
            f"{_days(row['browser_simulated']['age_days']):>10}   "
            f"{row['actual_elapsed_s']:>8.1f} s   "
            f"{only_text:<28} {aged_text:<26} {_days(server['age_days'])}, {same}")


HEADER = ("  " + f"{'age':>5}" + "   " + f"{'page clock':>10}" + "   " + f"{'real time':>11}"
          + "   " + f"{'cookies, page clock only':<28} " + f"{'cookies, aged restore':<26} "
          + "server session")


def format_experiment(results: dict) -> str:
    """The experiment as text: a line per age under one header."""
    lines = [f"Session-age experiment on {results['site']}",
             "Isolated environment: the bundled local site, test profiles only.", "", HEADER,
             "  " + "-" * (len(HEADER) - 2)]
    lines += [_row(row) for row in results["rows"]]
    lines += [
        "",
        "Four clocks, one session. The page's clock is the only one a test moves:",
        "  page clock        what scripts in the page compute (moved by the test)",
        "  real time         how long the session has really existed (not moved)",
        "  cookies           kept or dropped by the browser's own clock; only an aged",
        "                    restore changes them",
        "  server session    counted by the server's clock (never moved)",
    ]
    return "\n".join(lines)
