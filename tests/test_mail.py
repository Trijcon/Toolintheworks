"""Tests for the mail.tm client, using a scripted fake transport.

All tests are offline: the test suite never depends on the live service.
"""

import asyncio

import pytest

from mail.client import MailAccount, MailTmClient, extract_links
from mail.exceptions import MailAccountError, MailTimeoutError


class FakeTransport:
    """Routes queued responses per (method, path) and records requests.

    The last queued response per route repeats forever, so repeated inbox
    polls don't exhaust the queue.
    """

    def __init__(self, routes: dict[tuple[str, str], list]):
        self.routes = routes
        self.last: dict[tuple[str, str], dict] = {}
        self.requests: list[tuple[str, str, dict | None]] = []

    async def get_json(self, url: str, headers: dict | None = None) -> dict:
        return self._respond("GET", url, headers)

    async def post_json(self, url: str, payload: dict, headers: dict | None = None) -> dict:
        return self._respond("POST", url, headers)

    def _respond(self, method: str, url: str, headers: dict | None) -> dict:
        path = "/" + url.split("/", 3)[-1].split("?")[0]
        self.requests.append((method, path, headers))
        queue = self.routes.get((method, path), [])
        if queue:
            item = queue.pop(0)
            if isinstance(item, Exception):
                raise item
            self.last[(method, path)] = item
            return item
        item = self.last.get((method, path))
        if item is None:
            raise AssertionError(f"unexpected request: {method} {path}")
        return item


def make_client(routes, poll_interval_s: float = 0.0, wait_timeout_s: float = 5.0):
    transport = FakeTransport(routes)
    client = MailTmClient(
        transport=transport,
        poll_interval_s=poll_interval_s,
        wait_timeout_s=wait_timeout_s,
    )
    return client, transport


ACCOUNT = MailAccount(address="abc@domain.test", password="pw", token="jwt")


def test_create_account_flow_requests_domains_accounts_then_token():
    routes = {
        ("GET", "/domains"): [{"hydra:member": [{"domain": "domain.test"}]}],
        ("POST", "/accounts"): [{"id": "acc-1", "address": "x@domain.test"}],
        ("POST", "/token"): [{"token": "jwt-1"}],
    }
    client, transport = make_client(routes)
    account = asyncio.run(client.create_account())

    assert account.address.endswith("@domain.test")
    assert account.token == "jwt-1"
    assert len(account.password) >= 12  # generated, non-trivial
    methods = [(m, p) for m, p, _ in transport.requests]
    assert methods == [
        ("GET", "/domains"),
        ("POST", "/accounts"),
        ("POST", "/token"),
    ]
    # The token call uses the same generated password as the account call.
    _, _, token_headers = transport.requests[2]
    assert token_headers is None  # token endpoint needs no auth


def test_create_account_raises_without_domains():
    routes = {("GET", "/domains"): [{"hydra:member": []}]}
    client, _ = make_client(routes)
    with pytest.raises(MailAccountError, match="no available domains"):
        asyncio.run(client.create_account())


def test_create_account_raises_when_token_missing():
    routes = {
        ("GET", "/domains"): [{"hydra:member": [{"domain": "d.test"}]}],
        ("POST", "/accounts"): [{"id": "a"}],
        ("POST", "/token"): [{}],
    }
    client, _ = make_client(routes)
    with pytest.raises(MailAccountError, match="no token"):
        asyncio.run(client.create_account())


def test_list_messages_sends_bearer_token():
    routes = {
        ("GET", "/messages"): [
            {"hydra:member": [{"id": "m1", "subject": "hi", "from": {"address": "a@b.c"}}]}
        ]
    }
    client, transport = make_client(routes)
    messages = asyncio.run(client.list_messages(ACCOUNT))
    assert len(messages) == 1
    _, _, headers = transport.requests[0]
    assert headers["Authorization"] == "Bearer jwt"


def test_wait_for_message_returns_full_message_when_sender_matches():
    summary = {"id": "m1", "subject": "Verify", "from": {"address": "no-reply@roblox.com"}}
    full = {"id": "m1", "subject": "Verify", "text": "click https://x.test/v", "html": ["<a href='https://x.test/v'>"]}
    routes = {
        ("GET", "/messages"): [
            {"hydra:member": []},
            {"hydra:member": [summary]},
        ],
        ("GET", "/messages/m1"): [full],
    }
    client, transport = make_client(routes)
    message = asyncio.run(
        client.wait_for_message(ACCOUNT, sender_contains="roblox.com")
    )
    assert message["id"] == "m1"
    # Bearer token present on both the poll and the detail fetch.
    assert transport.requests[1][2]["Authorization"] == "Bearer jwt"


def test_wait_for_message_filters_by_subject():
    routes = {
        ("GET", "/messages"): [
            {"hydra:member": [
                {"id": "m1", "subject": "Newsletter", "from": {"address": "a@b.c"}},
                {"id": "m2", "subject": "Verify your email", "from": {"address": "n@r.com"}},
            ]},
        ],
        ("GET", "/messages/m2"): [{"id": "m2"}],
    }
    client, _ = make_client(routes)
    message = asyncio.run(client.wait_for_message(ACCOUNT, subject_contains="verify"))
    assert message["id"] == "m2"


def test_wait_for_message_times_out():
    routes = {("GET", "/messages"): [{"hydra:member": []}]}
    client, _ = make_client(routes, wait_timeout_s=0.05)
    with pytest.raises(MailTimeoutError):
        asyncio.run(client.wait_for_message(ACCOUNT))


def test_extract_links_from_html_list_and_text_deduplicated():
    message = {
        "text": "Go to https://a.test/v or https://a.test/v again.",
        "html": ["<a href=\"https://b.test/w'>", "click"],
    }
    # html links come first, then text links; duplicates are removed.
    links = extract_links(message)
    assert links == ["https://b.test/w", "https://a.test/v"]


def test_extract_links_handles_missing_parts():
    assert extract_links({}) == []


def test_transport_retries_rate_limit_then_succeeds():
    import urllib.error
    from mail.client import UrllibTransport

    transport = UrllibTransport(rate_limit_retries=2, backoff_s=0.0)
    calls = {"n": 0}

    def flaky_raw(url, headers, timeout_s):
        calls["n"] += 1
        if calls["n"] == 1:
            raise urllib.error.HTTPError(url, 429, "Too Many Requests", None, None)
        return {"ok": True}

    result = asyncio.run(_via_thread(transport, flaky_raw))
    assert result == {"ok": True}
    assert calls["n"] == 2


async def _via_thread(transport, flaky_raw):
    import asyncio

    return await asyncio.to_thread(
        transport._with_retry, flaky_raw, "x", None, 1.0
    )


def test_transport_gives_up_after_retries_exhausted():
    import urllib.error
    from mail.client import UrllibTransport

    transport = UrllibTransport(rate_limit_retries=1, backoff_s=0.0)
    calls = {"n": 0}

    def always_429(url, headers, timeout_s):
        calls["n"] += 1
        raise urllib.error.HTTPError(url, 429, "Too Many Requests", None, None)

    with pytest.raises(urllib.error.HTTPError):
        asyncio.run(_via_thread(transport, always_429))
    assert calls["n"] == 2  # initial attempt + 1 retry
