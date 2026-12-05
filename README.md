# Toolintheworks

Async browser-fleet orchestrator built on Playwright: launch browsers, run
automation jobs at scale with retries and a job ledger, bind identities to
proxies, and use pluggable Roblox / captcha / temp-mail integrations.

## Setup

```bash
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
python -m playwright install chromium
copy .env.example .env   # optional - only needed for login/account flows
```

## CLI

```bash
python main.py test                 # launch, navigate to Roblox, print the URL, shut down
python main.py browser              # open Roblox in a visible window, Ctrl+C to exit
python main.py login                # log in (ROBLOX_USERNAME/EMAIL + ROBLOX_PASSWORD), save the session

python -m fleet status [db]         # job counts for a fleet database
python -m fleet enqueue KIND [db] --payload '{"json": ...}'
```

Neither `test` nor `browser` needs credentials. A successful login saves
cookies to `roblox_state.json` (gitignored - treat it like a password).

## Modules

| Package   | Purpose                                                            |
|-----------|--------------------------------------------------------------------|
| browser/  | Playwright lifecycle: manager, sessions, persistent profiles, page clock, local test site, errors |
| roblox/   | Login flow, username validation/generation, session persistence    |
| captcha/  | Async 2Captcha client (FunCaptcha tasks; blob capture via examples/)|
| mail/     | mail.tm disposable-mailbox client (create address, poll inbox)     |
| fleet/    | Job ledger + worker pool + proxies + identities + Redis backend    |

Note: mail.tm domains sit on disposable-email blocklists, so some sites
reject them at signup; the interface is provider-agnostic enough to swap.

## The fleet

```python
import asyncio
from fleet import JobSpec, JobStore, WorkerPool

async def fetch_title(payload):
    async with BrowserManager(headless=True) as mgr:
        session = await mgr.new_session()
        page = await session.navigate(payload["url"])
        return {"url": page.url}

async def main():
    store = JobStore("fleet.db")
    store.enqueue(JobSpec(kind="fetch_title", payload={"url": "https://example.com"}))
    pool = WorkerPool(store, handlers={"fetch_title": fetch_title}, concurrency=5)
    print(await pool.run_until_idle())   # {'queued': 0, 'running': 0, 'done': 1, ...}
```

- **Retries**: failed attempts re-queue with exponential backoff up to
  `max_attempts`, then the job is `exhausted` - all visible via
  `python -m fleet status`
- **Proxies**: `ProxyPool` hands out IPs round-robin or sticky per identity
  (`fleet.proxies`)
- **Identities**: per-identity browser profile + separate cookie store
  (`fleet.identities`)
- **Distributed mode**: run the same pool against `RedisJobStore` on every
  machine; jobs claim atomically through Redis, so a VPS worker and your
  PC can share one queue. See `examples/fleet_smoke.py` for a full run.

## Browser sessions

A **profile** is one browser that is closed between runs and keeps what it
stored: cookies, local storage, cache, history. Opening it launches a
browser on that profile directory, so the session simply continues.
Nothing is added between opens - a profile's history is the list of opens
recorded with it (`sessions show NAME`).

```bash
python -m fleet sessions create tester
python -m fleet sessions open tester --url http://127.0.0.1:8000/
python -m fleet sessions open tester --url http://127.0.0.1:8000/ --age 30d
python -m fleet sessions snapshot tester --out states/tester.json
python -m fleet sessions restore copy --state states/tester.json --age 30d
python -m fleet sessions list | show tester | delete tester
python -m fleet sessions demo        # the whole lifecycle on a local test site
```

- **Persistent profile**: `create`, then `open` as often as needed.
  Headless by default, so it runs on a server (`--headed` to watch).
- **Reproducible states**: `snapshot` writes a Playwright storage-state
  file; `restore` empties a profile and loads one, requesting nothing
  from any site, so a test returns to one known state as often as it likes.
- **Configurable age**, as two different things on purpose:
  - `open --age 30d` starts the *page's* clock 30 days after the session
    began (Playwright's Clock API). Scripts in the page see an old
    session. The browser's own clock (cookie lifetimes, cache) and the
    server's clock do not move.
  - `restore --age 30d` moves every cookie's expiry 30 days closer and
    leaves out the ones that lapsed - the part a page clock cannot do.
- **Where that is allowed**: `--age` / `--now` are refused for any URL
  that is not a local address unless `--authorized` states that the
  environment permits time-simulation tests. It is a stated limit, not a lock.

`python -m fleet sessions demo` shows all of it against a small site the
tool serves on 127.0.0.1, and prints what the page and the server each see
at every step. Nothing leaves the machine.

`workflow run signup --profile NAME` runs a workflow in a persistent
profile. `profiles/` holds real sessions and is gitignored, like `states/`.

### Keeping sessions alive: the session manager

```bash
python -m fleet sessions manage --init                    # writes sessions.toml
python -m fleet sessions manage --config sessions.toml   # runs until stopped
python -m fleet sessions metrics [--json]
```

The manager creates the profiles its configuration lists and gives each
one its rules (durations are written like `30m`, `6h`, `30d`):

| Rule                | Meaning                                                     |
|---------------------|-------------------------------------------------------------|
| `maintain_every`    | open it, check it, snapshot it (`"never"` switches it off)  |
| `expires_after`     | retire the session at this age                              |
| `renew_after`       | report "due for renewal" from this age                      |
| `snapshot_every`    | snapshot after every N good maintenances (0 = never)        |
| `keep_snapshots`    | automatic snapshots kept per profile (0 = all)              |
| `open_attempts`     | tries to open it before a failed open counts (default 2)    |
| `on_unhealthy`      | `restore` \| `recreate` \| `retire` \| `ignore`              |
| `replace_on_retire` | a retired profile continues as a fresh session              |

A round opens each due profile (several at a time, each in its own
browser), checks that a health page loads, snapshots it, and puts it right
when it is not healthy. A start that fails is tried `open_attempts` times
before it counts: Chromium quarantines a damaged file and starts again by
itself, and restoring a profile that would have started costs it
everything since its last snapshot. A maintenance a crash left in the
middle is checked first on restart. One manager runs per profile root, and
a profile another process holds is skipped and stays due.

Everything is written to `profiles.db` and to `events.jsonl` (one JSON
line per event); `sessions metrics` adds it up: runs, unhealthy,
restored, retired, mean and longest duration.

### Measuring what an age really is

`python -m fleet sessions experiment` restores one session at 1, 7, 30, 90
and 365 days older and measures four clocks separately: the page's clock
(moved by the test), the real time elapsed (seconds), cookie expiration
(the browser's own clock, after an aged restore) and the server's view of
the session age (never moved). It shows the limit plainly: a test can age
the browser's side of a session, not the server's.

### Does the workflow complete? (measured)

```bash
python -m app acceptance --repeat 3 --json results.json
```

A real account flow - visit, sign up, verify, log in, then close the
browser and reopen it and still be signed in - through the project's own
workflow engine and run store, on the bundled local test site, for every
kind of session. Per scenario it reports attempts, how many ended
completed, the time, human interventions, what recovered, and why anything
stopped. `--repeat` runs every scenario that many times on fresh profiles.

Measured on 2026-12-05 (Windows, headless Chromium, `--repeat 3`; 75 runs
in 196 s, the longest 8.4 s):

| Scenario                              | Ended completed | Time   | What happened |
|---------------------------------------|-----------------|--------|---------------|
| fresh session                         | 0 of 6          | 18.6 s | the account flow works; a session without a profile cannot survive a restart |
| persistent profile                    | 4 of 4          | 7.7 s  | first run 3.3 s; again 1.6 s, already signed in |
| restored 1 day older                  | 3 of 3          | 4.6 s  | still signed in |
| restored 30, 90, 365 days older       | 3 of 3 each     | 28.2 s | cookies expired; logged in again after 2 gate waits |
| profile with its own locale and agent | 2 of 2          | 4.7 s  | the page saw the profile's user agent and language |
| crash mid-run, then resume            | 3 of 3          | 7.3 s  | resumed at the interrupted step; 3 of 6 steps re-run |
| crash after a checkpoint, then resume | 3 of 3          | 13.9 s | signed-in state on disk; 2 of 7 steps re-run |
| damaged file, the manager first       | 6 of 6          | 14.1 s | opened on the second try; nothing restored |
| damaged file, the workflow first      | 6 of 6          | 22.5 s | the engine's own retry carried the run |
| profile that will not open            | 6 of 6          | 39.2 s | the run fails for good; the manager's restore brings the session back |
| human gate                            | 3 of 3          | 9.7 s  | blocked; still blocked when resumed with nothing changed; done after one person's help |
| human gate, a session the site knows  | 3 of 3          | 4.6 s  | never asked |
| site refuses logins, then recovers    | 3 of 3          | 21.1 s | failed after 6 attempts; resumed at that step |

Three human interventions, one per human gate. This is a site the tool
controls: it shows what the engine does under each condition, not what
any other site allows.

The engine parks a blocked run with the step's own reason and resumes it
at that step. A *failed* run stays failed until it is resumed with
`WorkflowEngine.execute(..., retry_failed=True)`, which continues at the
failed step (the acceptance suite does that once the site recovers).
`workflow resume` for the signup workflow still re-runs it from the start
with the same identity.

### What a crash keeps, and the checkpoint

The browser does not write a cookie to disk as soon as it gets it. In a
direct test, a browser killed hard 0 s or 12 s after receiving a session
cookie left none on disk - after another page load or another API call
just the same - while one killed 35 s later did. A clean close writes it
at once. So after a hard kill, a session that changed in the last half
minute may be gone. `browser.acceptance.step_checkpoint` closes and
reopens the profile right after the login step for that reason, and any
workflow that changes a session and may be interrupted should do the same.
A run that is merely interrupted is a different matter: the engine
persists every finished step, and the resume picks up at the first step
without a success.

### Unattended operation: the service, the supervisor, endurance

```bash
python -m fleet service --init                      # writes service.toml
python -m fleet service --config service.toml       # runs until stopped
python -m fleet endurance --hours 24 --every-s 300 --work endurance
```

`fleet service` is one process that keeps the work going: schedules queue
their runs on an interval (a missed interval queues ONE run, not one per
missed period), the recovery supervisor starts them, resumes recoverable
failures with exponential backoff (bounded by `max_resumes`), parks runs
that need a person, and takes over runs whose executor died (a stale
lease). The session manager can keep the browser profiles healthy on its
own schedule. Health prints one line per interval and lands in
`health.json` next to the database; SIGINT/SIGTERM wind everything down
and close the store. `deploy/toolintheworks.service` is the systemd unit.

Workflows are checkpointed: a state-changing step's success is recorded
only after its browser state was saved to a digest-verified file, so the
record never claims a session a crash could have lost - a resumed run is
put back into the newest saved state and only the steps after it re-run.

The evidence, in `tests/test_autonomy_live.py` (real browsers and real
processes, 127.0.0.1 only): a service killed hard mid-run is recovered by
the next start (log: one `started`, one `requeued`, one `completed`), and
two services on one database execute a scheduled run exactly once.

`fleet endurance` schedules the acceptance workflow on an interval for as
long as asked and reports completion rate, recovery and its latency,
execution times, duplicates, human interventions, failure
classifications and the process's memory (first to last). Measured
locally (2 minutes, a run every 20s): 6 runs, 6 completed, 0 duplicates,
0 interventions, mean 1.9s / max 3.2s. The 24-hour number is the same
command on the VPS. `deploy/verify_linux.py` runs the whole verification
on a fresh machine; it needs no keys, proxy or network.

## Tests

```bash
python -m pytest -q
```

Offline by design: Playwright, 2Captcha, mail.tm and Redis are all faked,
so the suite needs no browser, network, keys or server (570 tests). The
opt-in files start real headless Chromium against the bundled local test
site only - the session lifecycle, the session manager, the age
experiment, the acceptance suite, and the autonomy evidence (a killed
service recovered, duplicates refused), about 4 minutes:

```bash
TOOLINTHEWORKS_LIVE=1 python -m pytest tests/test_sessions_live.py tests/test_autonomy_live.py
```

## Configuration

Read from environment variables (a `.env` file is loaded automatically):

| Variable          | Values                  | Default  |
|-------------------|-------------------------|----------|
| BROWSER_TYPE      | chromium/firefox/webkit | chromium |
| BROWSER_HEADLESS  | true/false              | false    |
| BROWSER_TIMEOUT   | milliseconds            | 30000    |
| ROBLOX_USERNAME   | login username          | -        |
| ROBLOX_EMAIL      | login email             | -        |
| ROBLOX_PASSWORD   | login password          | -        |
| TWOCAPTCHA_API_KEY| 2Captcha key (paid)     | -        |
