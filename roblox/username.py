"""Username validation and generation for Roblox.

Roblox exposes a public, unauthenticated validation endpoint on its signup
context (verified live 2026-12):

    GET https://auth.roblox.com/v2/usernames/validate
        ?request.username=<name>&request.birthday=04/15/02&request.context=Signup

    -> {"code": <int>, "message": <str>}   (code 0 = usable)

Known codes (from live probes; unknown codes pass through unchanged):
    0 usable, 1 already in use, 3 must be 3-20 characters,
    5 at most one underscore, 6 no spaces.

Generation uses word-list combos (verb+noun+adjective+2 digits) with a
syllable-based fallback, retrying until the API reports the name usable -
the same recipe as community tools, reimplemented on our async stack.
"""

import asyncio
import json
import logging
import random
import urllib.parse
import urllib.request
from dataclasses import dataclass

logger = logging.getLogger(__name__)

VALIDATE_URL = "https://auth.roblox.com/v2/usernames/validate"

CODE_OK = 0
CODE_IN_USE = 1
CODE_LENGTH = 3
CODE_UNDERSCORE = 5
CODE_SPACES = 6

MAX_LEN = 20
MIN_LEN = 3

VERBS = (
    "swift", "silent", "rapid", "brave", "clever", "lucky", "cosmic", "iron",
    "wild", "calm", "fierce", "sneaky", "bold", "golden", "shadow", "turbo",
    "hyper", "midnight", "electric", "frozen",
)
NOUNS = (
    "fox", "wolf", "eagle", "tiger", "dragon", "rider", "hunter", "racer",
    "ninja", "pirate", "wizard", "knight", "panda", "cobra", "falcon", "ghost",
    "pixel", "rocket", "storm", "comet",
)
ADJECTIVES = (
    "one", "two", "prime", "nova", "blaze", "frost", "volt", " apex".strip(),
    "storm", "flash", "spark", "quest", "rush", "wave", "beat", "core",
    "dash", "peak", "edge", "ray",
)
SYLLABLE_CONS = ("br", "cr", "fl", "gr", "kn", "pl", "sh", "tr", "tw", "z")
SYLLABLE_VOWEL = ("a", "e", "i", "o", "u", "oo", "ee", "ai", "ou")


class UrllibTransport:
    """Default transport: GET JSON via urllib off the event loop's thread."""

    async def get_json(self, url: str, timeout_s: float = 10.0) -> dict:
        def request() -> dict:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=timeout_s) as response:
                return json.loads(response.read().decode("utf-8"))

        return await asyncio.to_thread(request)


@dataclass(frozen=True)
class UsernameCheck:
    """Result of validating one candidate username."""

    username: str
    code: int
    message: str

    @property
    def is_usable(self) -> bool:
        return self.code == CODE_OK


class UsernameValidator:
    """Checks candidate usernames against Roblox's signup validation API."""

    def __init__(self, transport: object | None = None, birthday: str = "04/15/02"):
        self.transport = transport if transport is not None else UrllibTransport()
        self.birthday = birthday

    async def check(self, username: str) -> UsernameCheck:
        query = urllib.parse.urlencode(
            {
                "request.username": username,
                "request.birthday": self.birthday,
                "request.context": "Signup",
            }
        )
        try:
            data = await self.transport.get_json(f"{VALIDATE_URL}?{query}")
        except Exception as exc:
            from roblox.exceptions import RobloxError

            raise RobloxError(f"Username validation request failed: {exc}") from exc
        return UsernameCheck(
            username=username, code=int(data.get("code", -1)), message=data.get("message", "")
        )


def _random_digits(count: int) -> str:
    return "".join(random.choices("0123456789", k=count))


def generate(*, max_len: int = MAX_LEN) -> str:
    """A word-list combo candidate, trimmed to Roblox's length rules."""
    candidate = (
        random.choice(VERBS) + random.choice(NOUNS) + random.choice(ADJECTIVES)
        + _random_digits(2)
    )
    return candidate[:max_len]


def generate_syllable(*, max_len: int = MAX_LEN) -> str:
    """A pronounceable gibberish fallback when word combos keep colliding."""
    parts = []
    length = 0
    while length < max_len - 2:
        chunk = random.choice(SYLLABLE_CONS) + random.choice(SYLLABLE_VOWEL)
        if length + len(chunk) > max_len - 2:
            break
        parts.append(chunk)
        length += len(chunk)
    name = "".join(parts).capitalize() + _random_digits(2)
    return name[:max_len]


async def find_available(
    validator: UsernameValidator,
    *,
    max_attempts: int = 20,
    max_len: int = MAX_LEN,
) -> UsernameCheck:
    """Generate candidates until one passes validation.

    Word-list combos first, then the syllable fallback; raises
    RobloxError if nothing usable is found within ``max_attempts``.
    """
    from roblox.exceptions import RobloxError

    last: UsernameCheck | None = None
    for attempt in range(1, max_attempts + 1):
        if attempt <= max_attempts // 2:
            username = generate(max_len=max_len)
        else:  # word combos keep colliding - switch to gibberish fallback
            username = generate_syllable(max_len=max_len)
        check = await validator.check(username)
        logger.debug("Attempt %d: %s -> %s", attempt, username, check.message)
        if check.is_usable:
            logger.info("Found usable username %r after %d attempts.", username, attempt)
            return check
        last = check
    raise RobloxError(
        f"No usable username after {max_attempts} attempts "
        f"(last: {last.username!r} -> {last.message!r})."
    )


async def find_available_syllable(
    validator: UsernameValidator, *, max_attempts: int = 20, max_len: int = MAX_LEN
) -> UsernameCheck:
    """Same loop as :func:`find_available` but syllable-only generation."""
    from roblox.exceptions import RobloxError

    last: UsernameCheck | None = None
    for attempt in range(1, max_attempts + 1):
        check = await validator.check(generate_syllable(max_len=max_len))
        if check.is_usable:
            return check
        last = check
    raise RobloxError(
        f"No usable username after {max_attempts} attempts "
        f"(last: {last.username!r} -> {last.message!r})."
    )
