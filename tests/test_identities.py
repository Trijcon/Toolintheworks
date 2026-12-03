"""Tests for identities: profiles, cookie separation, session kwargs."""

import asyncio
import json

import pytest

from fleet.identities import Identity, IdentityRegistry
from fleet.proxies import ProxyPool, as_playwright
from fakes import FakePlaywrightHandle


PROFILE = {
    "user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) TestUA/1.0",
    "locale": "en-US",
    "timezone_id": "America/New_York",
    "viewport": {"width": 1280, "height": 720},
}


def test_identity_requires_id():
    with pytest.raises(ValueError):
        Identity(id="")


def test_registry_add_get_and_duplicate_rejected():
    registry = IdentityRegistry()
    registry.add(Identity(id="acct-1", profile=PROFILE))
    assert registry.get("acct-1").profile["locale"] == "en-US"
    with pytest.raises(ValueError):
        registry.add(Identity(id="acct-1"))
    assert registry.ids == ["acct-1"]


def test_registry_unknown_identity_raises():
    with pytest.raises(KeyError):
        IdentityRegistry().get("ghost")


def test_registry_persists_to_json(tmp_path):
    path = str(tmp_path / "identities.json")
    registry = IdentityRegistry(path)
    registry.add(Identity(id="acct-1", profile=PROFILE, state_path=str(tmp_path / "s.json")))
    registry.save()

    reopened = IdentityRegistry(path)
    identity = reopened.get("acct-1")
    assert identity.profile == PROFILE
    assert identity.state_path == str(tmp_path / "s.json")
    on_disk = json.loads((tmp_path / "identities.json").read_text())
    assert on_disk["identities"][0]["id"] == "acct-1"


def test_registry_save_without_path_raises():
    with pytest.raises(ValueError):
        IdentityRegistry().save()


def test_session_kwargs_include_profile(tmp_path):
    registry = IdentityRegistry()
    identity = Identity(id="i", profile=dict(PROFILE))
    kwargs = registry.session_kwargs(identity)
    assert kwargs["user_agent"] == PROFILE["user_agent"]
    assert kwargs["viewport"] == PROFILE["viewport"]
    assert "storage_state" not in kwargs  # no state file yet
    assert "proxy" not in kwargs


def test_missing_state_file_is_skipped(tmp_path):
    registry = IdentityRegistry()
    identity = Identity(id="i", profile={}, state_path=str(tmp_path / "missing.json"))
    assert "storage_state" not in registry.session_kwargs(identity)


def test_existing_state_file_is_passed(tmp_path):
    state_file = tmp_path / "state.json"
    state_file.write_text("{}", encoding="utf-8")
    registry = IdentityRegistry()
    identity = Identity(id="i", profile={}, state_path=str(state_file))
    assert registry.session_kwargs(identity)["storage_state"] == str(state_file)


def test_proxy_is_merged_into_session_kwargs():
    registry = IdentityRegistry()
    pool = ProxyPool(["http://user:pass@proxy1.test:8000"])
    entry = pool.acquire(key="i")
    kwargs = registry.session_kwargs(Identity(id="i"), proxy=entry)
    assert kwargs["proxy"] == as_playwright(entry)


def test_identity_end_to_end_through_manager(fake_playwright, tmp_path):
    from browser.manager import BrowserManager

    state_file = tmp_path / "state.json"
    state_file.write_text("{}", encoding="utf-8")
    registry = IdentityRegistry()
    pool = ProxyPool(["http://user:pass@proxy1.test:8000"])
    identity = Identity(id="acct-1", profile=dict(PROFILE), state_path=str(state_file))

    async def scenario():
        async with BrowserManager() as manager:
            proxy = pool.acquire(identity.id)
            return await manager.new_session(**registry.session_kwargs(identity, proxy))

    session = asyncio.run(scenario())
    kwargs = session.context.init_kwargs
    assert kwargs["user_agent"] == PROFILE["user_agent"]
    assert kwargs["storage_state"] == str(state_file)
    assert kwargs["proxy"]["username"] == "user"
    assert fake_playwright.playwright.stop_calls == 1
