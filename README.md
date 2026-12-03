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
| browser/  | Playwright lifecycle: manager, sessions (own context each), errors |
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

## Tests

```bash
python -m pytest -q
```

Offline by design: Playwright, 2Captcha, mail.tm and Redis are all faked,
so the suite needs no browser, network, keys or server (170+ tests).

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
