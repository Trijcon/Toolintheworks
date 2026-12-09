"""Async client for the 2Captcha captcha-solving API (JSON, v2).

Only two endpoints are used:

    POST /createTask      {"clientKey", "task"}        -> {"taskId"}
    POST /getTaskResult   {"clientKey", "taskId"}      -> {"status": "processing"|"ready", "solution"}
    POST /getBalance      {"clientKey"}                -> {"balance"}

Roblox's captcha is Arkose FunCaptcha, so the solve entry point is
:meth:`TwoCaptchaClient.solve_funcaptcha`, which uses the
``FunCaptchaTaskProxyless`` task type. The HTTP transport is injectable so
tests run without network access; the default transport wraps urllib in
``asyncio.to_thread`` (keeps the package dependency-free).

Real solves cost money and need ``TWOCAPTCHA_API_KEY`` - all offline tests
use a fake transport, and the client is never called live by the test suite (NO MORE OFFLINE TESTS AS OF 12/7/2026)
"""

import asyncio
import json
import logging
import os
import urllib.error
import urllib.request
from dataclasses import dataclass, field

from .exceptions import CaptchaTaskError, CaptchaTimeoutError

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://api.2captcha.com"

# Arkose public key served by Roblox's login and signup captchas. It can
# change; callers may override it.
ROBLOX_PUBLIC_KEY = "A2A14B1D-1AF3-C791-9BBC-EE33CB7A8A43"


class UrllibTransport:
    """Default transport: JSON POST via urllib off the event loop's thread."""

    async def post_json(self, url: str, payload: dict, timeout_s: float = 30.0) -> dict:
        def request() -> dict:
            data = json.dumps(payload).encode("utf-8")
            req = urllib.request.Request(
                url, data=data, headers={"Content-Type": "application/json"}
            )
            with urllib.request.urlopen(req, timeout=timeout_s) as response:
                return json.loads(response.read().decode("utf-8"))

        return await asyncio.to_thread(request)


@dataclass
class TwoCaptchaClient:
    """Thin async client around the 2Captcha in-app API."""

    api_key: str
    base_url: str = DEFAULT_BASE_URL
    poll_interval_s: float = 5.0
    solve_timeout_s: float = 240.0
    transport: object = field(default_factory=UrllibTransport)

    def __post_init__(self):
        if not self.api_key:
            raise CaptchaTaskError("A 2Captcha API key is required (TWOCAPTCHA_API_KEY).")

    async def _post(self, path: str, payload: dict) -> dict:
        url = f"{self.base_url.rstrip('/')}/{path.lstrip('/')}"
        body = {"clientKey": self.api_key, **payload}
        try:
            data = await self.transport.post_json(url, body)
        except Exception as exc:
            raise CaptchaTaskError(f"Request to {path} failed: {exc}") from exc
        if data.get("errorId", 0) != 0:
            code = data.get("errorCode", "UNKNOWN")
            description = data.get("errorDescription", "no description")
            raise CaptchaTaskError(f"2Captcha error {code}: {description}")
        return data

    async def balance(self) -> float:
        """Return the account balance."""
        data = await self._post("getBalance", {})
        return float(data.get("balance", 0.0))

    async def solve_funcaptcha(
        self,
        website_url: str,
        public_key: str = ROBLOX_PUBLIC_KEY,
        *,
        subdomain: str | None = None,
        blob_data: str | None = None,
    ) -> str:
        """Solve an Arkose FunCaptcha challenge and return the login token.

        Args:
            website_url: The page showing the captcha (e.g. the login URL).
            public_key: The Arkose public key of the target site.
            subdomain: Override the Arkose API subdomain when the page's
                iframe src points at a custom one (e.g. roblox-api.arkoselabs.com).
            blob_data: The ``data[blob]`` value when the page supplies one.
        """
        task: dict = {
            "type": "FunCaptchaTaskProxyless",
            "websiteURL": website_url,
            "websitePublicKey": public_key,
        }
        if subdomain:
            task["funcaptchaApiJSSubdomain"] = subdomain
        if blob_data:
            task["data"] = json.dumps({"blob": blob_data})

        created = await self._post("createTask", {"task": task})
        task_id = created.get("taskId")
        if not task_id:
            raise CaptchaTaskError("createTask returned no taskId.")

        logger.info("Captcha task created (id %s); polling for a solution.", task_id)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.solve_timeout_s
        while True:
            data = await self._post(
                "getTaskResult", {"taskId": task_id}
            )
            status = data.get("status")
            if status == "ready":
                token = (data.get("solution") or {}).get("token")
                if not token:
                    raise CaptchaTaskError("Task finished without a solution token.")
                logger.info("Captcha solved (task id %s).", task_id)
                return token
            if loop.time() >= deadline:
                raise CaptchaTimeoutError(
                    f"Captcha task {task_id} not solved within {self.solve_timeout_s:.0f}s."
                )
            await asyncio.sleep(self.poll_interval_s)


def resolve_api_key() -> str:
    """Read TWOCAPTCHA_API_KEY from the environment (loads .env)."""
    from dotenv import load_dotenv

    load_dotenv()
    return os.environ.get("TWOCAPTCHA_API_KEY", "").strip()
