# VPS deployment

The signup workflow runs fully autonomously on a VPS: Roblox only ever
sees your **residential proxy IP**, never the VPS's datacenter IP.

## Requirements

- Ubuntu 22.04 / 24.04 VPS, 2 GB+ RAM, root access
- Residential proxy with sticky sessions (e.g. your 2Captcha proxy)
- Capzy API key (PerimeterX solver)

## Setup

As root on the VPS:

```bash
REPO_URL=https://github.com/Trijcon/Toolintheworks.git
bash <(curl -fsSL https://raw.githubusercontent.com/Trijcon/Toolintheworks/main/deploy/vps-setup.sh)
```

Or clone manually and run `deploy/vps-setup.sh` from the repo.

Then edit `/opt/toolintheworks/.env`:

```
CAPZY_API_KEY=capzy_xxx
PROXY_URL=http://user:pass@residential-host:port
```

## Run

```bash
cd /opt/toolintheworks
xvfb-run -a ./.venv/bin/python -m app signup
```

- `xvfb-run -a` provides the virtual display the OS-level form driver needs
- The PX challenge is solved server-side (Capzy) and seeded before
  navigation — the press-and-hold never appears
- Outcome: exit 0 = account created, exit 2 = blocked (external
  verification parked), exit 1 = failure (see `python -m app registrations show`)

## Distributed fleet (optional)

For multiple workers sharing one queue, run Redis and point workers at it:

```bash
# on the VPS (or any host):
apt-get install -y redis-server

# workers anywhere:
python -m fleet worker --backend redis://redis-host:6379/0 \
    --env vps --handlers roblox.jobs:HANDLERS
```

Job routing: `--runs-on vps` jobs run only on VPS workers; untagged jobs
run anywhere.

## Security notes

- `.env` is chmod 600 and gitignored — it holds your Capzy key and proxy
  credentials
- `app.db` / `states/` hold account credentials — also gitignored
- Keep the VPS patched; nothing else listens externally by default
