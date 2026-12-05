#!/usr/bin/env bash
# Verify the tool on this machine - the one to run on the VPS once, before
# relying on anything. Needs no keys, proxy or network (127.0.0.1 only).
# Run from the repository root with the project's venv python:
#   ./.venv/bin/python deploy/verify_linux.py

set -e
cd "$(dirname "$0")/.."

PY="${PYTHON:-.venv/bin/python}"
echo "== python: $($PY --version | tr -d '\n') =="

echo "== offline suite =="
PYTHONIOENCODING=utf-8 $PY -m pytest -q --no-header -p no:cacheprovider | tail -1

echo "== real-browser suite (headless Chromium, 127.0.0.1 only) =="
TOOLINTHEWORKS_LIVE=1 PYTHONIOENCODING=utf-8 $PY -m pytest -q --no-header \
    -p no:cacheprovider tests/test_sessions_live.py tests/test_autonomy_live.py | tail -1

echo "== autonomy: a killed service is recovered by the next start =="
echo "   (covered by tests/test_autonomy_live.py above)"

echo "== service smoke: starter config + one supervisor pass =="
$PY -m fleet service --config /tmp/toolintheworks-verify.toml --init >/dev/null
$PY -m fleet service --config /tmp/toolintheworks-verify.toml --once >/dev/null && echo "   ok"
rm -f /tmp/toolintheworks-verify.toml

echo "== endurance harness, 2 minutes =="
$PY -m fleet endurance --minutes 2 --every-s 20 --work /tmp/toolintheworks-endurance \
    2>&1 | grep "\[endurance\] report" || true
rm -rf /tmp/toolintheworks-endurance

echo "== ALL CHECKS RAN (see the pass/fail counts above) =="
