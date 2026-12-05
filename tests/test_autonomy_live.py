"""The autonomy evidence, on real browsers and real processes:

- a service process killed hard mid-run: a restarted service takes the
  interrupted run over (its lease went stale) and brings it home;
- two services on one database: the run executes once.

Opt in with TOOLINTHEWORKS_LIVE=1. Browsers talk to 127.0.0.1 only.
"""

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    not os.environ.get("TOOLINTHEWORKS_LIVE"),
    reason="starts real browsers and processes: set TOOLINTHEWORKS_LIVE=1 to run",
)

SERVICE_CONFIG = """\
[storage]
db = "{db}"
profiles = "{profiles}"

[supervisor]
poll_interval_s = 0.3
concurrency = 2
lease_s = 6.0
heartbeat_interval_s = 2.0
backoff_base_s = 1.0
health_interval_s = 3600.0

[[schedules]]
name = "acceptance"
workflow = "acceptance"
every_s = 3600.0
[schedules.params]
base_url = "{base_url}"
username = "{username}"
password = "Autonomy-Pass1!"
profile = "{profile}"
"""


def service_config(tmp_path, base_url, username, profile) -> Path:
    path = tmp_path / "service.toml"
    # forward slashes: a backslash path is invalid in a TOML basic string
    # (a real deployment gotcha on Windows - the service names the mistake)
    path.write_text(SERVICE_CONFIG.format(
        db=(tmp_path / "app.db").as_posix(),
        profiles=(tmp_path / "profiles").as_posix(),
        base_url=base_url, username=username, profile=profile), encoding="utf-8")
    return path


def start_service(config_path, log_path):
    return subprocess.Popen(
        [sys.executable, "-m", "fleet", "service", "--config", str(config_path)],
        stdout=subprocess.DEVNULL, stderr=open(log_path, "a", encoding="utf-8"))


def read_db(db_path, sql):
    """Read from a COPY of the database: a service killed hard on Windows
    leaves WAL files a fresh reader can choke on."""
    import shutil
    import sqlite3

    src, work = Path(db_path), Path(str(db_path) + ".readcopy")
    for suffix in ("", "-wal", "-shm"):
        try:
            shutil.copy(str(src) + suffix, str(work) + suffix)
        except OSError:
            pass
    conn = sqlite3.connect(str(work))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in conn.execute(sql).fetchall()]
    except sqlite3.OperationalError:
        return []                    # the service has not made its tables yet
    finally:
        conn.close()


def run_status(db_path):
    """The newest run's (status, current_step), from a copy."""
    rows = read_db(db_path, "SELECT status, current_step FROM workflow_runs "
                           "ORDER BY id DESC LIMIT 1")
    row = rows[0] if rows else None
    return (row["status"], row["current_step"]) if row else (None, None)


def wait_for(predicate, timeout_s, step=0.2):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(step)
    return None


def test_a_service_killed_mid_run_is_recovered_by_the_next_start(tmp_path):
    from browser.profiles import load_state
    from browser.testsite import LocalTestSite

    with LocalTestSite(login_min_age_s=0.0) as site:
        db = tmp_path / "app.db"
        config = service_config(tmp_path, site.base_url, "autonomy-user", "auto")
        # the profile the schedule uses: a fresh one, so the FIRST run does
        # the whole flow (and takes long enough to be killed mid-run)
        work = tmp_path / "profiles"
        work.mkdir()

        first = start_service(config, tmp_path / "service1.log")
        try:
            # wait until a run is mid-flight (past open_site)
            mid = wait_for(lambda: (lambda s: s == ("running",) or (
                s[0] == "running" and s[1] not in ("", "open_site")))(
                run_status(str(db))), 30)
            assert mid, f"the run never took off: {run_status(str(db))}"
        finally:
            first.kill()                       # hard kill, mid-run
            first.wait()
        assert run_status(str(db))[0] == "running"      # cut off, no clean finish

        # a restarted service: the lease goes stale, the run is taken over
        second = start_service(config, tmp_path / "service2.log")
        try:
            done = wait_for(lambda: run_status(str(db))[0] == "completed", 90)
            log = (tmp_path / "service2.log").read_text(encoding="utf-8")
            assert done, (f"the restarted service never finished it: "
                          f"{run_status(str(db))}; log: {log[-900:]}")
        finally:
            second.terminate()
            second.wait()

        run = read_db(db, "SELECT * FROM workflow_runs ORDER BY id DESC LIMIT 1")[0]
        events = [e["kind"] for e in read_db(
            db, f"SELECT kind FROM run_events WHERE run_id = {run['id']} ORDER BY id")]
        params = json.loads(run["params"])

        assert events.count("started") == 1 and events.count("requeued") == 1
        assert "completed" in events and events.count("completed") == 1
        # the checkpoint: the login's state file verifies its digest
        saved, note = load_state(
            work / "snapshots" / params["profile"]
            / f"run-{run['id']}-login.json")
        assert saved["cookies"] and note["profile"] == params["profile"]


def test_two_services_on_one_database_execute_a_run_once(tmp_path):
    from browser.testsite import LocalTestSite

    with LocalTestSite(login_min_age_s=0.0) as site:
        db = tmp_path / "app.db"
        config = service_config(tmp_path, site.base_url, "duplicate-user", "dup")
        (tmp_path / "profiles").mkdir()

        services = [start_service(config, tmp_path / f"svc{n}.log")
                    for n in range(2)]
        try:
            assert wait_for(lambda: run_status(str(db))[0] == "completed", 90), \
                f"nobody finished it: {run_status(str(db))}; logs: " + " || ".join(
                    (tmp_path / f"svc{n}.log").read_text(encoding="utf-8")[-600:]
                    for n in range(2))
            # give the second service a moment to see the completed run
            time.sleep(2)
        finally:
            for proc in services:
                proc.terminate()
            for proc in services:
                proc.wait()

        run = read_db(db, "SELECT * FROM workflow_runs ORDER BY id DESC LIMIT 1")[0]
        events = [e["kind"] for e in read_db(
            db, f"SELECT kind FROM run_events WHERE run_id = {run['id']} ORDER BY id")]

        assert events.count("started") == 1          # exactly one executor took it
        assert events.count("completed") == 1
