"""Suppress Windows passkey prompts in automation browsers.

Roblox offers passkey creation after signup verification; the page calls
navigator.credentials.create(), which pops the native Windows Hello
dialog. Attaching a CDP virtual authenticator makes those calls resolve
silently against a software credential - no OS dialog.
"""

from playwright.async_api import Page


async def attach_virtual_authenticator(page: Page) -> None:
    """Resolve WebAuthn (passkey) requests silently for this page's context."""
    cdp = await page.context.new_cdp_session(page)
    await cdp.send("WebAuthn.enable")
    await cdp.send(
        "WebAuthn.addVirtualAuthenticator",
        {"options": {"protocol": "ctap2", "transport": "internal", "automaticPresenceSimulation": False}},
    )
