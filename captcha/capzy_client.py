"""Capzy client: PerimeterX press-and-hold solver (AntiPerimeterXTask).

PerimeterX/HUMAN press-and-hold challenges (e.g. Roblox signup) cannot be
passed by scripted gestures - the behavioral engine rejects them. Solving
services do it server-side and return the PX clearance cookies (_px3/_px2/
_pxhd), which are CRYPTOGRAPHICALLY BOUND TO THE SOLVING IP. Therefore:

- a residential/mobile/ISP proxy is REQUIRED (datacenter IPs fail trust
  scoring), and
- the browser session must route through the SAME proxy and use the
  RETURNED User-Agent, or the cookies are rejected on replay.

Protocol (same shape as 2Captcha): POST /createTask, poll POST
/getTaskResult until status == "ready". Solution contains ``token``,
``cookies`` (list of {name, value, domain, path}) and ``userAgent``.

Apply with Playwright::

    context = await browser.new_context(proxy=..., user_agent=solution["userAgent"])
    await context.add_cookies(solution["cookies"])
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

DEFAULT_BASE_URL = "https://api.capzy.ai"


class UrllibTransport:
    """JSON POST via urllib off the event loop's thread.

    Sends a browser User-Agent: api.capzy.ai sits behind Cloudflare and
    403s the default python-urllib UA.
    """

    BROWSER_UA = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )

    async def post_json(self, url: str, payload: dict, timeout_s: float = 30.0) -> dict:
        def request() -> dict:
            data = json.dumps(payload).encode("utf-8")
            req = urllib.request.Request(
                url,
                data=data,
                headers={"Content-Type": "application/json", "User-Agent": self.BROWSER_UA},
            )
            with urllib.request.urlopen(req, timeout=timeout_s) as response:
                return json.loads(response.read().decode("utf-8"))

        return await asyncio.to_thread(request)


@dataclass
class PxSolution:
    """PX clearance for one (IP, user-agent) pair."""

    token: str
    cookies: list = field(default_factory=list)  # [{name, value, domain, path}, ...]
    user_agent: str = ""


@dataclass
class CapzyClient:
    """Solves PerimeterX press-and-hold challenges via the Capzy API."""

    api_key: str
    base_url: str = DEFAULT_BASE_URL
    poll_interval_s: float = 3.0
    solve_timeout_s: float = 180.0
    transport: object = field(default_factory=UrllibTransport)

    def __post_init__(self):
        if not self.api_key:
            raise CaptchaTaskError("A Capzy API key is required (CAPZY_API_KEY).")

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
            raise CaptchaTaskError(f"Capzy error {code}: {description}")
        return data

    async def solve_perimeterx(
        self,
        website_url: str,
        *,
        proxy: dict | None = None,
        pxvid: str | None = None,
        px_app_id: str | None = None,
        pxhd: str | None = None,
    ) -> PxSolution:
        """Solve the PX challenge protecting ``website_url``.

        Args:
            website_url: The protected PARENT page (never the challenge
                iframe URL - that triggers ERROR_INVALID_PARAMS).
            proxy: Playwright-style proxy dict ``{"server": "http://host:port",
                "username": ..., "password": ...}`` - the SAME proxy the
                browser session will use. Required in practice: clearance
                cookies are bound to the solving IP.
            pxvid: The page's _pxvid cookie value, when known (binds the
                clearance to your visitor session).
            px_app_id: PX tenant id (e.g. "PXzC5j78di") from
                client.perimeterx.net/<pxAppId>/main.min.js.
            pxhd: Hardened-device cookie value, when set by the site.
        """
        task: dict = {"type": "AntiPerimeterXTask", "websiteURL": website_url}
        if pxvid:
            task["uuid"] = pxvid
        if px_app_id:
            task["pxAppId"] = px_app_id
        if pxhd:
            task["_pxhd"] = pxhd
        if proxy:
            server = proxy.get("server", "")
            proxy_login = proxy.get("username")
            proxy_password = proxy.get("password")
            if "@" in server:  # scheme://user:pass@host:port inline auth
                cred_part, server = server.split("@", 1)
                creds = cred_part.split("://", 1)[-1]
                if ":" in creds:
                    login, pwd = creds.split(":", 1)
                    proxy_login = proxy_login or login
                    proxy_password = proxy_password or pwd
            if "://" in server:
                scheme, address = server.split("://", 1)
            else:
                scheme, address = "http", server
            task["proxyType"] = scheme
            task["proxyAddress"] = address.split(":")[0]
            task["proxyPort"] = int(address.rsplit(":", 1)[1])
            if proxy_login:
                task["proxyLogin"] = proxy_login
            if proxy_password:
                task["proxyPassword"] = proxy_password

        created = await self._post("createTask", {"task": task})
        task_id = created.get("taskId")
        if not task_id:
            raise CaptchaTaskError("createTask returned no taskId.")
        logger.info("Capzy PX task created (id %s); polling.", task_id)

        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.solve_timeout_s
        while True:
            data = await self._post("getTaskResult", {"taskId": task_id})
            status = data.get("status")
            if status == "ready":
                solution = data.get("solution") or {}
                cookies = solution.get("cookies") or []
                token = solution.get("token") or next(
                    (c["value"] for c in cookies if c.get("name") == "_px3"), ""
                )
                user_agent = solution.get("userAgent", "")
                if not cookies and not token:
                    raise CaptchaTaskError("Task finished without PX cookies.")
                logger.info("Capzy PX solved (task id %s, %d cookies).", task_id, len(cookies))
                return PxSolution(token=token, cookies=cookies, user_agent=user_agent)
            if loop.time() >= deadline:
                raise CaptchaTimeoutError(
                    f"Capzy task {task_id} not solved within {self.solve_timeout_s:.0f}s."
                )
            await asyncio.sleep(self.poll_interval_s)


def resolve_api_key() -> str:
    """Read CAPZY_API_KEY from the environment (loads .env)."""
    from dotenv import load_dotenv

    load_dotenv()
    return os.environ.get("CAPZY_API_KEY", "").strip()
