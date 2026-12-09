"""WIP


"""

import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
# the live suites set this themselves; the offline step must stay offline
ENV = {k: v for k, v in os.environ.items() if k != "TOOLINTHEWORKS_LIVE"}
ENV["PYTHONIOENCODING"] = "utf-8"
LIVE_ENV = {**ENV, "TOOLINTHEWORKS_LIVE": "1"}

failures: list = []


def step(label: str, argv: list, *, timeout_s: float, env: dict) -> bool:
    """Run one step with its output going straight to the terminal: a
    suite that takes minutes must never look hung."""
    print(f"\n== {label} ==", flush=True)
    started = time.time()
    try:
        proc = subprocess.run([sys.executable, *argv], cwd=str(REPO), env=env,
                              timeout=timeout_s)
    except subprocess.TimeoutExpired:
        failures.append(label)
        print(f"   FAILED: exceeded {timeout_s:.0f}s")
        return False
    if proc.returncode != 0:
        failures.append(label)
        print(f"   FAILED (exit {proc.returncode}) after "
              f"{time.time() - started:.0f}s")
        return False
    print(f"-- {label}: ok ({time.time() - started:.0f}s)")
    return True


def main() -> int:
    print(f"== python: {sys.version.split()[0]} at {sys.executable} ==", flush=True)

    step("offline suite",
         ["-m", "pytest", "-q", "--no-header", "-p", "no:cacheprovider"],
         timeout_s=900, env=ENV)

    step("real-browser suite + autonomy evidence (headless Chromium, 127.0.0.1)",
         ["-m", "pytest", "-q", "--no-header", "-p", "no:cacheprovider",
          "tests/test_sessions_live.py", "tests/test_autonomy_live.py"],
         timeout_s=1200, env=LIVE_ENV)

    print("\n== service smoke: starter configuration + one supervisor pass ==",
          flush=True)
    sys.path.insert(0, str(REPO))            # the script lives in deploy/
    from fleet.service import ServiceConfig, write_starter_config
    tmp = Path(tempfile.mkdtemp(prefix="titw-verify-"))
    config = tmp / "service.toml"

    try:
        write_starter_config(config)
        ServiceConfig.from_file(config)          # the starter must parse
        proc = subprocess.run(
            [sys.executable, "-m", "fleet", "service", "--config", str(config),
             "--once"], cwd=str(REPO), env=ENV, text=True, capture_output=True,
            timeout=120)
        if proc.returncode == 0:
            print("   ok")
        else:
            failures.append("service smoke")
            print(f"   FAILED (exit {proc.returncode}): {proc.stderr[-300:]}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print("\n== endurance harness, 2 minutes, a run every 20s ==", flush=True)
    work = Path(tempfile.mkdtemp(prefix="titw-endurance-"))
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "fleet", "endurance", "--minutes", "2",
             "--every-s", "20", "--work", str(work)],
            cwd=str(REPO), env={**ENV, "TOOLINTHEWORKS_LIVE": ""}, text=True,
            capture_output=True, timeout=600)
        report = work / "endurance-report.json"
        if proc.returncode == 0 and report.exists():
            import json

            data = json.loads(report.read_text(encoding="utf-8"))
            print(f"   runs: {data['runs']}, by status: {data['by_status']}, "
                  f"duplicates: {data['duplicates']}, "
                  f"interventions: {data['human_interventions']}")
            if data["runs"] and data["completion_rate"] == 1.0:
                print("   ok")
            else:
                failures.append("endurance completion")
                print("   FAILED: not every run completed")
        else:
            failures.append("endurance harness")
            err = (proc.stderr or "").splitlines()
            print(f"   FAILED (exit {proc.returncode}); "
                  f"stderr tail: {err[-3:] if err else '(none)'}")
    finally:
        shutil.rmtree(work, ignore_errors=True)

    print("\n== summary ==", flush=True)
    if failures:
        print(f"FAILED: {', '.join(failures)}")
        return 1
    print("everything passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
