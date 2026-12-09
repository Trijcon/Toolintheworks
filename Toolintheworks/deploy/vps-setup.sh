#!/usr/bin/env bash
# VPS setup for Toolintheworks (Ubuntu 22.04 / 24.04 / newer, 2GB+ RAM).
# Run as root, or as a sudo user (the tree is handed back to that user):
#   sudo bash vps-setup.sh
# Then edit /opt/toolintheworks/.env and run:
#   cd /opt/toolintheworks && xvfb-run -a ./.venv/bin/python -m app workflow run signup

set -euo pipefail

APP_DIR="/opt/toolintheworks"
REPO_URL="${REPO_URL:-https://github.com/Trijcon/Toolintheworks.git}"
# The application layer (python -m app) lives on this branch until it is
# merged to main; override with BRANCH=... if yours differs.
BRANCH="${BRANCH:-feature/fleet-core}"

echo "== Toolintheworks VPS setup =="
echo "App dir: ${APP_DIR}  branch: ${BRANCH}"

# 1. System packages: python + venv, git, and a virtual display with a
#    clipboard (xvfb/xclip) for the OS-level form driver. Chromium's own
#    libraries come from `playwright install --with-deps` below, which
#    knows the right package names per release.
echo "== Installing system packages =="
apt-get update -qq
apt-get install -y -qq python3 python3-venv python3-pip git xvfb x11-utils xclip

# 2. Clone or update the repo
if [ -d "${APP_DIR}/.git" ]; then
    echo "== Updating existing repo =="
    cd "${APP_DIR}"
    git checkout "${BRANCH}"
    git pull origin "${BRANCH}"
else
    echo "== Cloning repo =="
    git clone --branch "${BRANCH}" "${REPO_URL}" "${APP_DIR}"
    cd "${APP_DIR}"
fi

# 3. Virtualenv + dependencies
python3 -m venv .venv
./.venv/bin/pip install --upgrade pip -q
./.venv/bin/pip install -r requirements.txt -q

# 4. Playwright Chromium with its system libraries
if ! ./.venv/bin/python -m playwright install --with-deps chromium; then
    echo "== --with-deps failed; installing Chromium libraries explicitly =="
    # the t64 renames on newer releases make some names virtual
    apt-get install -y -qq libnss3 libnspr4 libatk1.0-0t64 libatk-bridge2.0-0t64 \
        libcups2t64 libdrm2 libxkbcommon0 libxcomposite1 libxdamage1 libxfixes3 \
        libxrandr2 libgbm1 libasound2t64 \
    || apt-get install -y -qq libnss3 libnspr4 libatk1.0-0 libatk-bridge2.0-0 \
        libcups2 libdrm2 libxkbcommon0 libxcomposite1 libxdamage1 libxfixes3 \
        libxrandr2 libgbm1 libasound2
    ./.venv/bin/python -m playwright install chromium
fi

# 5. .env — create from template if missing (DO NOT overwrite existing secrets)
if [ ! -f .env ]; then
    cp .env.example .env
    chmod 600 .env
    echo "== .env created at ${APP_DIR}/.env — EDIT IT NOW: =="
    echo "   CAPZY_API_KEY=capzy_xxx        # PerimeterX solver"
    echo "   PROXY_URL=http://user:pass@host:port   # residential, sticky session"
    echo "   (TWOCAPTCHA_API_KEY optional)"
else
    echo "== .env already exists; keeping it =="
fi

# 6. Hand the tree back to the invoking user when run through sudo, so
#    git pull, app.db writes and the browser work without root.
if [ -n "${SUDO_USER:-}" ] && [ "${SUDO_USER}" != "root" ]; then
    chown -R "${SUDO_USER}:${SUDO_USER}" "${APP_DIR}"
    echo "== Ownership given to ${SUDO_USER} =="
fi

echo "== Setup complete =="
echo
echo "Free rehearsal (fills the form, never clicks Sign Up):"
echo "  cd ${APP_DIR} && xvfb-run -a ./.venv/bin/python -m app workflow run signup --dry-run"
echo
echo "One real signup (exit 0 = created, 2 = parked at the press-and-hold, 1 = failure):"
echo "  cd ${APP_DIR} && xvfb-run -a ./.venv/bin/python -m app workflow run signup"
echo
echo "Results:"
echo "  ./.venv/bin/python -m app workflow status"
echo "  ./.venv/bin/python -m app accounts list"
echo "  ./.venv/bin/python -m app accounts export --format json --out accounts.json"
echo
echo "Fleet worker (inside tmux; silent while idle):"
echo "  ./.venv/bin/python -m fleet worker --backend redis://127.0.0.1:6379/0 --env vps --handlers roblox.jobs:HANDLERS"
