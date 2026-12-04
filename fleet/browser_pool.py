"""Shared browser session pool.

Instead of launching a new browser per job (heavy: ~300MB+ each), a pool
keeps N browser sessions alive and lends them to jobs. A broken session
(ctx closed / browser crashed) is detected on acquire and replaced with a
fresh one, so the pool self-heals.

Usage inside a handler (via closure over the pool):

    pool = BrowserPool(manager, size=3)

    async def fetch_title(payload):
        async with pool.session() as s:
            page = await s.navigate(payload["url"])
            return {"title": await page.title()}

The session returns to the pool automatically, even when the handler
raises.
"""

import asyncio
import logging
from contextlib import asynccontextmanager

logger = logging.getLogger(__name__)


class BrowserPool:
    """Lends pre-warmed browser sessions to jobs; self-heals broken ones."""

    def __init__(self, manager, size: int = 2, **session_kwargs):
        if size < 1:
            raise ValueError(f"size must be >= 1, got {size}.")
        self.manager = manager
        self.size = size
        self.session_kwargs = session_kwargs
        self._sessions: list = []
        self._idle: asyncio.Queue = asyncio.Queue()
        self._started = False

    async def start(self) -> None:
        """Open the browser and warm all sessions (idempotent)."""
        if self._started:
            return
        await self.manager.start()
        for _ in range(self.size):
            session = await self.manager.new_session(**self.session_kwargs)
            self._sessions.append(session)
            self._idle.put_nowait(session)
        self._started = True
        logger.info("Browser pool started with %d session(s).", self.size)

    def _is_healthy(self, session) -> bool:
        try:
            return not session.is_closed
        except Exception:
            return False

    async def _replace(self, old_session):
        """Close a broken session and create a replacement."""
        if old_session is not None:
            try:
                await old_session.close()
            except Exception:
                pass
            if old_session in self._sessions:
                self._sessions.remove(old_session)
        session = await self.manager.new_session(**self.session_kwargs)
        self._sessions.append(session)
        logger.warning("Replaced broken browser session in the pool.")
        return session

    @asynccontextmanager
    async def session(self, timeout_s: float = 60.0):
        """Wait for an idle session; returns it to the pool on exit."""
        await self.start()
        session = await asyncio.wait_for(self._idle.get(), timeout=timeout_s)
        if not self._is_healthy(session):
            session = await self._replace(session)
        try:
            yield session
        finally:
            if self._is_healthy(session):
                self._idle.put_nowait(session)
            else:
                asyncio.ensure_future(self._replace(session))

    def stats(self) -> dict:
        return {"total": len(self._sessions), "idle": self._idle.qsize()}

    async def aclose(self) -> None:
        """Shut the pool and browser down."""
        while not self._idle.empty():
            try:
                self._idle.get_nowait()
            except asyncio.QueueEmpty:
                break
        await self.manager.stop()
        self._sessions.clear()
        self._started = False
