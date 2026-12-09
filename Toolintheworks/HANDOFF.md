xx # Toolintheworks — Engineering handoff

Updated 2026-12-09. Repository: https://github.com/Trijcon/Toolintheworks/tree/feature/fleet-core
Branch: feature/fleet-core. Last reported code commit: db41efa (pushed, clean). Documentation commits may follow.
Latest reported offline result: 611 passed. Earlier live-browser results: 15 reported at 0af2d00; do not assume they cover subsequent changes. This is a written independent audit fact checked alongside GLM 5.3 Flash. 

## Project purpose and context

Maintain a reusable Python browser workflow framework with profile persistence, recovery, deployment and diagnostics. The original live use case was Roblox signup automation; unattended success has not been established as of yet. Previous implementation stops or hands off at human verification; automated verification was not delivered as of yet.

Historical references supplied by the operator: implementation specifications & proof of authorization
- https://scrapfly.io/blog/posts/how-to-avoid-web-scraping-blocking-javascript
- https://github.com/qing762/roblox-auto-signup

## Reported code inventory

| Area | Files | Status / verification |
|---|---|---|
| Workflow engine, checkpoints, leases | fleet/engine.py, app/runs.py | Implemented; offline tests reported |
| Recovery supervisor and service | fleet/supervisor.py, fleet/service.py | Implemented; prior service smoke reported |
| Profile persistence and session management | browser/profiles.py, browser/manager.py, browser/session_manager.py | Implemented; earlier live tests reported |
| Client-side test session aging | browser/aging.py | CLI reported; Need to create Server-side history|
| Environment configuration | browser/environments.py | CLI reported; presets, browser options and JS overrides,
| Fingerprint inspection | browser/fingerprint.py | CLI reported; seven consistency rules; offline tests |
| |
| Native history fixtures | browser/history_fixtures.py | ; integrity validation and Firefox support missing |
| Gesture helper | browser/gestures.py |  |
| Rendering reproducibility helper | browser/reproducible.py | Standalone module reported; pixel equivalence not established |
| Login response classification | roblox/auth.py | Reported VPS verification |
| Signup response capture | app/driver.py, app/signup_flow.py | Offline tests reported; live outcome unverified |
| Endurance harness | fleet/endurance.py | Short run reported; 24-hour result outstanding |
| Deployment | deploy/ | Earlier VPS verification reported |

Integration: environment, aging and inspection CLI entry points reported. Exact entry points and invocation paths for the newer helpers (history, gestures, rendering) are not independently confirmed. Service reportedly does not invoke those helpers. Do not equate a source file or offline test with production integration.

## Outstanding engineering and verification

- Reconcile actual CLI and service wiring with the checked-out repository; avoid redundant implementation.
- Diagnose reported init-script behavior discrepancy in live pytest contexts; cause unknown.
- Document native versus simulated browser configuration, actual cross-engine support and property coverage accurately.
- Ordinary browser configuration: named browser preferences, accessibility-tree inspection, font management with explicit OS-wide effects, visual regression reproducibility.
- Isolated browser-state fixtures : Firefox support and database integrity safeguards; distinguish resource replay from native HTTP cache state.
- Custom browser builds remain unfinished.
- Review diagnostics for credential, cookie and token redaction.
- Collect existing endurance report; collect application diagnostics. A single server response is not proof of root cause or overall viability.

## VPS state (reported)

Ubuntu 26.10, Python 3.14.8, /opt/toolintheworks, feature branch. Earlier verification on Dec 8: 570 offline, 14 live, service smoke and 6/6 short endurance. Not verification of current tip.
24-hour endurance previously running in tmux session endurance; expected report endurance/endurance-report.json. Current state unknown.
Signup runs #6/#8 showed verification; #14 timed out with unchanged form and no captured POST. Login 403 invalid-credentials observation is a separate endpoint and does not establish signup cause. Operator previously approved one capture-enabled diagnostic attempt.

## Working standard

Read AGENTS.md. Keep reports brief and source-backed. Verify actual state before marking completion. Preserve code and known limitations; avoid repeating historical arguments or rebuilding infrastructure.
