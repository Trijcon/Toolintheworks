"""Exclusive claims that cannot outlive their holder: one process per file.

A claim is an operating-system lock on the first byte of a lock file. The
OS drops it the moment the holder's process exits - normally, on a crash,
on a reboot - so a dead process can never leave a claim behind, and two
processes can never both believe they hold one. The rest of the file
says who holds it, for error messages.
"""

import errno
import json
import logging
import os
import socket
import time
from datetime import datetime
from pathlib import Path

from .exceptions import ProfileInUseError

logger = logging.getLogger(__name__)

# "someone else holds this" arrives under different numbers per platform
_HELD = {errno.EAGAIN, errno.EACCES, errno.EDEADLK, errno.EWOULDBLOCK}
#: How long a held claim is given to clear on its own before it is reported.
GRACE_S = 0.25

if os.name == "nt":
    import msvcrt

    def _lock(fd: int) -> None:
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)

    def _unlock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def _lock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


class FileLock:
    """A claim on one file, held by one process at a time until released.

    ``acquire`` never waits: a claim that is held raises
    :class:`ProfileInUseError` at once, naming the holder. Whatever is
    passed as keyword arguments is written into the file (after the
    locked byte) for the next process to read.
    """

    def __init__(self, path, *, label: str = ""):
        self.path = Path(path)
        self.label = label or str(self.path)
        self._fd: int | None = None

    @property
    def is_held(self) -> bool:
        return self._fd is not None

    def holder(self) -> dict | None:
        """What the holder wrote into the file, as far as it can be read."""
        try:
            with open(self.path, "rb") as handle:
                # byte 0 is the lock itself; on Windows nobody else may read it
                handle.seek(1)
                raw = handle.read()
        except OSError:
            return None
        try:
            return json.loads(raw)
        except ValueError:
            return None

    def acquire(self, **info) -> None:
        if self._fd is not None:
            raise RuntimeError(f"{self.label} is already held by this lock object.")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # the OS releases a dead holder's claim a few milliseconds after it
        # exits: give it that long before telling the caller the claim is held
        deadline = time.monotonic() + GRACE_S
        while True:
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
            try:
                _lock(fd)
            except OSError as exc:
                os.close(fd)
                if exc.errno not in _HELD:
                    raise
                if time.monotonic() < deadline:
                    time.sleep(0.01)
                    continue
                raise ProfileInUseError(_in_use(self.label, self.holder())) from exc
            break
        self._fd = fd
        payload = {"pid": os.getpid(), "host": socket.gethostname(), "at": time.time(), **info}
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            os.ftruncate(fd, 0)
            os.write(fd, b"1" + json.dumps(payload).encode("utf-8"))
        except OSError as exc:
            # the claim itself is held; naming the holder is a courtesy
            logger.debug("Could not note the holder of %s: %s", self.path, exc)

    def release(self) -> None:
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            _unlock(fd)
        except OSError as exc:
            logger.warning("Could not release %s: %s", self.path, exc)
        finally:
            os.close(fd)

    def __enter__(self) -> "FileLock":
        self.acquire()
        return self

    def __exit__(self, *exc) -> bool:
        self.release()
        return False


def _in_use(label: str, holder: dict | None) -> str:
    if not holder:
        return f"{label} is in use by another process."
    since = datetime.fromtimestamp(holder["at"]).strftime("%H:%M:%S") if "at" in holder else "?"
    purpose = f" ({holder['purpose']})" if holder.get("purpose") else ""
    return (f"{label} is in use by pid {holder.get('pid')} on {holder.get('host')}{purpose} "
            f"since {since}.")
