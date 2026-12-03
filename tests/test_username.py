"""Tests for username validation and generation (offline; API faked)."""

import asyncio
import json

import pytest

from roblox.exceptions import RobloxError
from roblox.username import (
    CODE_IN_USE,
    CODE_OK,
    MAX_LEN,
    MIN_LEN,
    UsernameCheck,
    UsernameValidator,
    find_available,
    find_available_syllable,
    generate,
    generate_syllable,
)


class FakeTransport:
    def __init__(self, responses):
        self.queue = list(responses)
        self.last: dict | None = None
        self.requests: list[str] = []

    async def get_json(self, url: str) -> dict:
        self.requests.append(url)
        item = self.queue.pop(0) if self.queue else self.last
        if isinstance(item, Exception):
            raise item
        self.last = item
        return item


def make_validator(responses) -> tuple[UsernameValidator, FakeTransport]:
    transport = FakeTransport(responses)
    return UsernameValidator(transport=transport), transport


# -- validator --------------------------------------------------------------


def test_check_parses_code_and_message():
    validator, transport = make_validator([{"code": 1, "message": "Username is already in use"}])
    result = asyncio.run(validator.check("Builderman"))
    assert result == UsernameCheck("Builderman", 1, "Username is already in use")
    assert result.is_usable is False
    url = transport.requests[0]
    assert "auth.roblox.com/v2/usernames/validate" in url
    assert "request.username=Builderman" in url
    assert "request.context=Signup" in url


def test_check_success_code_zero():
    validator, _ = make_validator([{"code": 0, "message": "Username is valid"}])
    result = asyncio.run(validator.check("swiftfoxnova42"))
    assert result.is_usable is True
    assert result.code == CODE_OK


def test_check_network_failure_raises_roblox_error():
    validator, _ = make_validator([ConnectionError("down")])
    with pytest.raises(RobloxError, match="validation request failed"):
        asyncio.run(validator.check("anything"))


def test_check_missing_code_defaults_to_invalid():
    validator, _ = make_validator([{}])
    result = asyncio.run(validator.check("x"))
    assert result.is_usable is False
    assert result.code == -1


# -- generation -------------------------------------------------------------


def test_generated_names_respect_length_bounds():
    for _ in range(100):
        name = generate()
        assert MIN_LEN <= len(name) <= MAX_LEN
        syllable = generate_syllable()
        assert MIN_LEN <= len(syllable) <= MAX_LEN


def test_syllable_names_are_letters_then_digits():
    for _ in range(50):
        name = generate_syllable()
        assert name[:-2].isalpha()
        assert name[-2:].isdigit()


def test_generation_uses_randomness():
    names = {generate() for _ in range(20)}
    assert len(names) > 1  # not stuck on one candidate


# -- find_available loop ----------------------------------------------------


def test_find_available_returns_first_usable():
    validator, transport = make_validator(
        [
            {"code": CODE_IN_USE, "message": "Username is already in use"},
            {"code": CODE_IN_USE, "message": "Username is already in use"},
            {"code": CODE_OK, "message": "Username is valid"},
        ]
    )
    result = asyncio.run(find_available(validator))
    assert result.is_usable is True
    assert len(transport.requests) == 3


def test_find_available_exhausts_and_reports_last_error():
    validator, _ = make_validator([{"code": CODE_IN_USE, "message": "in use"}])
    with pytest.raises(RobloxError, match="No usable username after 4 attempts"):
        asyncio.run(find_available(validator, max_attempts=4))


def test_find_available_syllable_works():
    validator, _ = make_validator([{"code": 5, "message": "underscore"}, {"code": 0, "message": "ok"}])
    result = asyncio.run(find_available_syllable(validator, max_attempts=5))
    assert result.is_usable


def test_json_payload_of_check():
    check = UsernameCheck("abc", 0, "Username is valid")
    assert json.dumps(check.code) == "0"  # serializable for fleet results
