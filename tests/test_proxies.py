"""Tests for the proxy pool: parsing, rotation, sticky binding, liveness."""

import asyncio

import pytest

from fleet.exceptions import NoProxyAvailableError
from fleet.proxies import ProxyPool, as_playwright
from fakes import FakePlaywrightHandle


PROXIES = [
    "http://user1:pass1@proxy1.test:8000",
    "http://user2:pass2@proxy2.test:8000",
    "http://proxy3.test:8000",
]


def test_parse_extracts_server_and_credentials():
    pool = ProxyPool(PROXIES)
    entry = pool.acquire()
    assert entry.server == "http://proxy1.test:8000"
    assert entry.username == "user1"
    assert entry.password == "pass1"


def test_parse_requires_host_and_port():
    with pytest.raises(ValueError):
        ProxyPool(["http://no-port.test"])
    with pytest.raises(ValueError):
        ProxyPool(["not a proxy"])


def test_duplicates_are_ignored():
    pool = ProxyPool(PROXIES + [PROXIES[0]])
    assert pool.stats() == {"total": 3, "alive": 3}


def test_invalid_policy_rejected():
    with pytest.raises(ValueError):
        ProxyPool(PROXIES, policy="random")


def test_round_robin_cycles_through_alive_proxies():
    pool = ProxyPool(PROXIES, policy="round_robin")
    seen = [pool.acquire().url for _ in range(3)]
    assert seen == PROXIES  # one full cycle in order
    assert pool.acquire().url == PROXIES[0]  # wraps


def test_sticky_key_always_gets_same_proxy():
    pool = ProxyPool(PROXIES, policy="sticky")
    first = pool.acquire(key="account-42")
    for _ in range(3):
        assert pool.acquire(key="account-42") is first
    # Different keys get different proxies.
    assert pool.acquire(key="account-7").url != first.url


def test_sticky_rebinds_when_bound_proxy_dies():
    pool = ProxyPool(PROXIES, policy="sticky")
    first = pool.acquire(key="account-42")
    pool.mark_dead(first)
    rebound = pool.acquire(key="account-42")
    assert rebound is not first
    assert rebound.alive
    assert pool.acquire(key="account-42") is rebound  # new sticky binding


def test_mark_dead_removes_from_rotation_and_exhausts_pool():
    pool = ProxyPool(PROXIES, policy="round_robin")
    for _ in range(3):
        pool.mark_dead(pool.acquire())
    assert pool.alive_count == 0
    with pytest.raises(NoProxyAvailableError):
        pool.acquire()


def test_mark_dead_unknown_proxy_is_ignored():
    pool = ProxyPool(PROXIES)
    from fleet.proxies import _parse_proxy

    pool.mark_dead(_parse_proxy("http://ghost.test:1"))
    assert pool.alive_count == 3


def test_empty_pool_raises():
    with pytest.raises(NoProxyAvailableError):
        ProxyPool([]).acquire()


def test_as_playwright_includes_credentials_only_when_present():
    pool = ProxyPool(PROXIES)
    with_creds = as_playwright(pool.acquire(key="a"))
    assert with_creds == {
        "server": "http://proxy1.test:8000",
        "username": "user1",
        "password": "pass1",
    }
    plain_entry = pool.acquire(key="b")  # next in rotation: proxy2
    assert plain_entry.server == "http://proxy2.test:8000"
    assert as_playwright(plain_entry) == {
        "server": "http://proxy2.test:8000",
        "username": "user2",
        "password": "pass2",
    }
    credless = ProxyPool(["http://proxy3.test:8000"]).acquire()
    assert as_playwright(credless) == {"server": "http://proxy3.test:8000"}


def test_proxy_flows_through_manager_new_session(fake_playwright):
    from browser.manager import BrowserManager

    pool = ProxyPool(PROXIES)
    entry = pool.acquire(key="account-42")

    async def scenario():
        async with BrowserManager() as manager:
            return await manager.new_session(proxy=as_playwright(entry))

    session = asyncio.run(scenario())
    assert session.context.init_kwargs["proxy"] == {
        "server": "http://proxy1.test:8000",
        "username": "user1",
        "password": "pass1",
    }
    assert fake_playwright.playwright.stop_calls == 1
