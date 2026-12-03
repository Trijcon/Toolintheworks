# Toolintheworks

Roblox automation tool built on async Playwright.

## Setup

```bash
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
python -m playwright install chromium
copy .env.example .env   # optional - only needed for login/account flows
```

## Usage

```bash
python main.py test      # launch, navigate to Roblox, print the URL, shut down
python main.py browser   # open Roblox in a visible window, Ctrl+C to exit
python main.py login     # log in with ROBLOX_USERNAME/EMAIL + ROBLOX_PASSWORD and save the session
```

`test` and `browser` need no credentials; `login` needs an identity plus
password. A successful login saves cookies to `roblox_state.json`
(gitignored - treat it like a password).

## Modules

| Package   | Purpose                                                            |
|-----------|--------------------------------------------------------------------|
| browser/  | Playwright lifecycle: manager, sessions (own context each), errors |
| roblox/   | Login flow, authenticated-session check, storage-state persistence |
| captcha/  | Async 2Captcha client (FunCaptcha tasks for Roblox)                |
| mail/     | mail.tm disposable-mailbox client (create address, poll inbox)     |

Note: mail.tm domains sit on disposable-email blocklists, so some sites
reject them at signup; the interface is provider-agnostic enough to swap.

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

## Tests

```bash
python -m pytest -v
```

The suite runs against in-memory fakes of Playwright - no real browser or
network access needed.
