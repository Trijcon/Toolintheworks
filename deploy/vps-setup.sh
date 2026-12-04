#!/usr/bin/env bash
# VPS setup for Toolintheworks (Ubuntu 22.04 / 24.04, 2GB+ RAM).
# Run as root on a fresh VPS:
#   bash vps-setup.sh
# Then edit /opt/toolintheworks/.env and run:
#   cd /opt/toolintheworks && python -m app signup

set -euo pipefail

APP_DIR="/opt/toolintheworks"
REPO_URL="${REPO_URL:-https://github.com/Trijcon/Toolintheworks.git}"
BRANCH="${BRANCH:-main}"

echo "== Toolintheworks VPS setup =="
echo "App dir: ${APP_DIR}"

# 1. System packages: python, build deps for playwright, xvfb (virtual
#    display for the OS-level form driver), git
echo "== Installing system packages =="
apt-get update -qq
apt-get install -y -qq python3 python3-venv python3-pip git \
    xvfb x11-utils xclip \
    libnss3 libnspr4 libatk1.0-0 libatk-bridge2.0-0 libcups2 \
    libdrm2 libxkbcommon0 libxcomposite1 libxdamage1 libxfixes3 \
    libxrandr2 libgbm1 libasound2

# 2. Clone or update the repo
if [ -d "${APP_DIR}/.git" ]; then
    echo "== Updating existing repo =="
    cd "${APP_DIR}"
    git fetch origin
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

# 4. Playwright Chromium (+ system deps via --with-deps needs apt; already installed above)
./.venv/bin/python -m playwright install chromium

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

# 6. Virtual display service (the OS-level form driver needs an X display;
#    xvfb-run provides one per command)
echo "== Setup complete =="
echo
echo "Run a signup (through xvfb virtual display):"
echo "  cd ${APP_DIR} && xvfb-run -a ./.venv/bin/python -m app signup"
echo
echo "Other commands:"
echo "  ./.venv/bin/python -m app accounts list"
echo "  ./.venv/bin/python -m app accounts export --format json --out accounts.json"
echo "  ./.venv/bin/python -m fleet worker --backend redis://HOST:6379/0 --env vps --handlers roblox.jobs:HANDLERS"
