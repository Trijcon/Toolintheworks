"""Temp-mail client for mail.tm (https://docs.mail.tm).

The workflow: create a disposable address (:meth:`MailTmClient.create_account`),
then poll the inbox (:meth:`MailTmClient.wait_for_message`) until a matching
message arrives, e.g. a verification email. The free API requires no key but
is rate-limited to 8 requests/second - the default 2s poll interval stays
well under that.

Known limitation: mail.tm domains appear on disposable-email blocklists, so
strict sites may reject them at signup. The interface here is deliberately
narrow (create account, list/wait for messages, fetch one message) so an
alternative provider can be slotted in behind the same calls.

The HTTP transport is injectable; the default wraps urllib in
``asyncio.to_thread`` so the package needs no extra dependencies. Offline
tests use a scripted fake transport - the test suite never depends on the
live service.
"""

import asyncio
import json
import logging
import random
import string
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

from .exceptions import MailAccountError, MailTimeoutError

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://api.mail.tm"


class UrllibTransport:
    """Default transport: JSON GET/POST via urllib off the event loop's thread.

    mail.tm rate-limits bursts with HTTP 429 (the free API allows ~8
    requests/second per IP). Transient 429 responses are retried with a
    growing delay instead of failing the call.
    """

    def __init__(self, rate_limit_retries: int = 3, backoff_s: float = 2.0):
        self.rate_limit_retries = rate_limit_retries
        self.backoff_s = backoff_s

    async def get_json(self, url: str, headers: dict | None = None, timeout_s: float = 30.0) -> dict:
        return await asyncio.to_thread(self._with_retry, self._raw_get, url, headers, timeout_s)

    async def post_json(
        self, url: str, payload: dict, headers: dict | None = None, timeout_s: float = 30.0
    ) -> dict:
        return await asyncio.to_thread(
            self._with_retry, self._raw_post, url, payload, headers, timeout_s
        )

    def _with_retry(self, raw, *args):
        for attempt in range(self.rate_limit_retries + 1):
            try:
                return raw(*args)
            except urllib.error.HTTPError as exc:
                if exc.code != 429 or attempt == self.rate_limit_retries:
                    raise
                time.sleep(self.backoff_s * (attempt + 1))

    def _raw_get(self, url: str, headers: dict | None, timeout_s: float) -> dict:
        req = urllib.request.Request(url, headers=headers or {})
        with urllib.request.urlopen(req, timeout=timeout_s) as response:
            return json.loads(response.read().decode("utf-8"))

    def _raw_post(self, url: str, payload: dict, headers: dict | None, timeout_s: float) -> dict:
        data = json.dumps(payload).encode("utf-8")
        all_headers = {"Content-Type": "application/json", **(headers or {})}
        req = urllib.request.Request(url, data=data, headers=all_headers)
        with urllib.request.urlopen(req, timeout=timeout_s) as response:
            return json.loads(response.read().decode("utf-8"))


@dataclass(frozen=True)
class MailAccount:
    """A disposable mailbox and the credentials to read it."""

    address: str
    password: str
    token: str


def _random_string(length: int) -> str:
    return "".join(random.choices(string.ascii_lowercase + string.digits, k=length))


def extract_links(message: dict) -> list[str]:
    """Return every http(s) link found in a full message's html and text."""
    links: list[str] = []
    for part in ("html", "text"):
        content = message.get(part)
        if isinstance(content, list):  # mail.tm returns html as a list of chunks
            content = "".join(content)
        if not content:
            continue
        import re

        links.extend(re.findall(r"https?://[^\s\"'<>\\]+", content))
    seen: set[str] = set()
    return [link for link in links if not (link in seen or seen.add(link))]


class MailTmClient:
    """Async client for the mail.tm disposable-mail API."""

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        transport: object | None = None,
        poll_interval_s: float = 2.0,
        wait_timeout_s: float = 120.0,
    ):
        self.base_url = base_url.rstrip("/")
        self.transport = transport if transport is not None else UrllibTransport()
        self.poll_interval_s = poll_interval_s
        self.wait_timeout_s = wait_timeout_s

    async def _get(self, path: str, token: str | None = None) -> dict:
        headers = {"Authorization": f"Bearer {token}"} if token else None
        url = f"{self.base_url}{path}"
        try:
            return await self.transport.get_json(url, headers)
        except Exception as exc:
            raise MailAccountError(f"GET {path} failed: {exc}") from exc

    async def _post(self, path: str, payload: dict, token: str | None = None) -> dict:
        headers = {"Authorization": f"Bearer {token}"} if token else None
        url = f"{self.base_url}{path}"
        try:
            return await self.transport.post_json(url, payload, headers)
        except Exception as exc:
            raise MailAccountError(f"POST {path} failed: {exc}") from exc

    async def _first_domain(self) -> str:
        data = await self._get("/domains?page=1")
        domains = data.get("hydra:member") or []
        if not domains:
            raise MailAccountError("mail.tm reports no available domains.")
        return domains[0]["domain"]

    async def create_account(self, *, password: str | None = None) -> MailAccount:
        """Create a disposable mailbox and authenticate against it.

        A random local part and password are generated when not provided.
        """
        domain = await self._first_domain()
        address = f"{_random_string(10)}@{domain}"
        password = password or _random_string(16)

        account = await self._post("/accounts", {"address": address, "password": password})
        if not account.get("id"):
            raise MailAccountError("Account creation returned no id.")
        token_data = await self._post("/token", {"address": address, "password": password})
        token = token_data.get("token")
        if not token:
            raise MailAccountError("Authentication returned no token.")

        logger.info("Created temp mailbox %s.", address)
        return MailAccount(address=address, password=password, token=token)

    async def login(self, address: str, password: str) -> str:
        """Re-authenticate an existing mailbox; returns the bearer token."""
        token_data = await self._post("/token", {"address": address, "password": password})
        token = token_data.get("token")
        if not token:
            raise MailAccountError("mail.tm login returned no token.")
        return token

    async def list_messages(self, account: MailAccount) -> list[dict]:
        """Messages currently in the mailbox (summary form)."""
        data = await self._get("/messages?page=1", token=account.token)
        return data.get("hydra:member") or []

    async def get_message(self, account: MailAccount, message_id: str) -> dict:
        """Full message content (html, text, attachments metadata)."""
        return await self._get(f"/messages/{message_id}", token=account.token)

    async def wait_for_message(
        self,
        account: MailAccount,
        *,
        sender_contains: str | None = None,
        subject_contains: str | None = None,
        timeout_s: float | None = None,
    ) -> dict:
        """Poll the inbox until a matching message arrives; return it in full.

        Matching is a case-insensitive substring check on the sender address
        and/or subject; with no filters, the first message at all is returned.
        Raises MailTimeoutError when nothing matches within the budget.
        """
        timeout_s = timeout_s if timeout_s is not None else self.wait_timeout_s
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        sender_needle = (sender_contains or "").lower()
        subject_needle = (subject_contains or "").lower()

        logger.info(
            "Waiting up to %.0fs for a message (sender~%r subject~%r).",
            timeout_s,
            sender_contains,
            subject_contains,
        )
        while True:
            for summary in await self.list_messages(account):
                sender = str((summary.get("from") or {}).get("address", "")).lower()
                subject = str(summary.get("subject", "")).lower()
                if sender_needle and sender_needle not in sender:
                    continue
                if subject_needle and subject_needle not in subject:
                    continue
                logger.info("Matching message arrived: %r from %s.", subject, sender)
                return await self.get_message(account, summary["id"])
            if loop.time() >= deadline:
                raise MailTimeoutError(
                    f"No matching message within {timeout_s:.0f}s "
                    f"(sender~{sender_contains!r} subject~{subject_contains!r})."
                )
            await asyncio.sleep(self.poll_interval_s)
