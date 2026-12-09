"""Signup walk using PATCHRIGHT (stealth-patched Playwright fork).

Motivation (2026-12 findings): our stock Playwright Chromium leaks
automation signals (navigator.webdriver, CDP artifacts) and Roblox's
signup silently gates the password step even with human-cadence typing
and a pre-validated username. Patchright patches those signals at the
browser level; the API is a drop-in for playwright.async_api.


WIP this might need another work-around

