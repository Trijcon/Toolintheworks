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
```

Neither command requires Roblox credentials.

## Configuration

Read from environment variables (a `.env` file is loaded automatically):

| Variable         | Values                  | Default  |
|------------------|-------------------------|----------|
| BROWSER_TYPE     | chromium/firefox/webkit | chromium |
| BROWSER_HEADLESS | true/false              | false    |
| BROWSER_TIMEOUT  | milliseconds            | 30000    |
| ROBLOX_EMAIL     | login email             | -        |
| ROBLOX_PASSWORD  | login password          | -        |

## Tests

```bash
python -m pytest -v
```

The suite runs against in-memory fakes of Playwright - no real browser or
network access needed.
