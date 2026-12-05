# VPS deployment

The signup workflow runs on a VPS. The browser session - the page loads and
the signup itself - goes through your **residential proxy IP**, never the
VPS's datacenter IP. (Only two things use the VPS's own address: the captcha
service's API and Roblox's public username-availability check.) If the
captcha solve fails, the run stops before the signup page is ever loaded.

**Status (2026-12-04): not hands-off yet.** The captcha service clears the
page-level check before the page loads, so the signup form opens without a
challenge and the whole form is filled automatically. In the first real VPS
run, however, Roblox still showed its press-and-hold **after Sign Up**, and
the run parked as `blocked` rather than claiming success. Whether that was
only because the clearance was about a minute old by then is the open
question (see "Timing" below).

## Requirements

- Ubuntu 22.04 / 24.04 VPS, 2 GB+ RAM, sudo access
- Residential proxy with sticky sessions (e.g. your 2Captcha proxy)
- Capzy API key (PerimeterX solver)

## Setup

```bash
sudo bash -c "$(curl -fsSL https://raw.githubusercontent.com/Trijcon/Toolintheworks/feature/fleet-core/deploy/vps-setup.sh)"
```

Or clone manually and run `sudo bash deploy/vps-setup.sh` from the repo. The
script installs the packages, clones into `/opt/toolintheworks` (branch
`feature/fleet-core`, where the application layer lives until it is merged
to main), builds the virtualenv, installs Chromium, and hands the tree back
to your user.

Then edit `/opt/toolintheworks/.env` (keep it chmod 600):

```
CAPZY_API_KEY=capzy_xxx
PROXY_URL=http://user:pass@residential-host:port
```

To pick up new commits later: `cd /opt/toolintheworks && git pull`.

## Run one signup

```bash
cd /opt/toolintheworks
xvfb-run -a ./.venv/bin/python -m app workflow run signup
```

- `xvfb-run -a` gives the OS-level form driver a virtual display
- Before anything is paid for, the command checks that this machine can
  drive a display and the clipboard (it stops with the cause otherwise)
- The captcha pre-solve runs first (about 30-180 s; each step is logged
  with a timestamp), then the form is filled, Sign Up is clicked, and the
  run waits for Roblox's actual reaction: navigation past the form,
  inline errors, or the press-and-hold
- One line reports the browser exactly as the site's scripts see it
  (`browser as the site sees it: UA=... platform=... webdriver=...`)

### Timing

The clearance the captcha service returns rotates roughly every 60
seconds, so the form is used as soon as it is on screen instead of waiting
for every asset to load. The log's timestamps between `PX pre-solve:
solved` and `[driver] submit:` should stay well inside that window.

Exit codes: **0** = account created (confirmed against Roblox's session
API when possible), **2** = parked at the press-and-hold (`blocked`),
**1** = failure. A run that ends in anything but a confirmed navigation is
never recorded as a created account. On a non-zero exit the stopping step,
its reason, and a screenshot (`signup_workflow_<status>.png`) are printed
and saved.

### Free rehearsal first

```bash
xvfb-run -a ./.venv/bin/python -m app workflow run signup --dry-run
```

Fills the whole form but never clicks Sign Up: no account, no captcha
spend, no proxy traffic. If this ends in `workflow status: completed`, the
VPS can drive the form; any problem is reported at the step that hit it.

### Look at the results

```bash
./.venv/bin/python -m app workflow status        # runs + per-step status
./.venv/bin/python -m app accounts list          # created accounts
./.venv/bin/python -m app accounts export --format json --out accounts.json
```

`python -m app signup` is the older command for the same flow; it waits
for a human to do the press-and-hold instead of parking the run, so prefer
`workflow run` on a server.

### If it parks at the press-and-hold

On a server nobody can do the hold, so the run parks (`blocked`, exit 2)
with a screenshot of the page. Where someone is at the keyboard:

```bash
xvfb-run -a ./.venv/bin/python -m app workflow resume <RUN_ID>
```

reloads and refills the form with the same username and password and, if
the hold appears, waits for you to complete it (300 s by default,
`--hold-timeout`). A resume never "continues" on a blank tab: the form is
filled and submitted again, and only a confirmed move to the site records
the account.

### Browser sessions on the VPS

```bash
./.venv/bin/python -m fleet sessions demo        # the whole lifecycle on a local test site
./.venv/bin/python -m fleet sessions create main
xvfb-run -a ./.venv/bin/python -m app workflow run signup --profile main

# keep profiles alive in the background (inside tmux), and look at the record
./.venv/bin/python -m fleet sessions manage --init
./.venv/bin/python -m fleet sessions manage --config sessions.toml
./.venv/bin/python -m fleet sessions metrics

# does the workflow complete? measured on the local test site, real browsers
./.venv/bin/python -m app acceptance --repeat 3 --json acceptance.json
```

`sessions` opens its browser headless, so it needs no `xvfb-run`. A
profile keeps whatever its runs leave in `profiles/<name>/` (gitignored -
it holds sessions). `python -m fleet sessions --help` lists the rest.

Not yet run on a server: the session manager, the age experiment and the
acceptance suite have only been exercised on Windows (Python 3.13). Run
`acceptance` once on the host before relying on them there - it needs no
keys, proxy or network.

## Distributed fleet (optional)

For multiple workers sharing one queue, run Redis and point workers at it.

A worker is silent while idle, so it announces itself at startup:

```bash
# on the VPS (or any host):
sudo apt-get install -y redis-server

# workers anywhere (inside tmux on a server):
python -m fleet worker --backend redis://127.0.0.1:6379/0 \
    --env vps --handlers roblox.jobs:HANDLERS --concurrency 3
```

```
21:54:03 INFO fleet.__main__: Connected to queue redis://127.0.0.1:6379/0
21:54:03 INFO fleet.worker_runner: Worker starting: 3 handler(s) ['roblox.check_username', 'roblox.find_username', 'roblox.login'], concurrency=3, env='vps' - waiting for jobs
```

Smoke test from a second terminal (expects `done: 1`):

```bash
python -m fleet enqueue roblox.check_username --backend redis://127.0.0.1:6379/0 \
    --payload '{"username": "testuser123"}'
python -m fleet status --backend redis://127.0.0.1:6379/0
```

Job routing: `--runs-on vps` jobs run only on VPS workers; untagged jobs
run anywhere.

## Security notes

- `.env` is chmod 600 and gitignored - it holds your Capzy key and proxy
  credentials
- `app.db` / `states/` hold account credentials - also gitignored, as is
  the `accounts*.json` export (it contains passwords with
  `--include-secrets`)
- Queue URLs with a password are masked in logs and errors
- Keep the VPS patched; nothing else listens externally by default
