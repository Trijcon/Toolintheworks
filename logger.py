"""Application-wide logging setup.

setup_logger() attaches a rotating file handler (roblox_tool.log) and a
console handler to the root logger, so every module logging through
logging.getLogger(__name__) lands in both places. Never log credentials,
authentication cookies, or secrets - redact_url() keeps userinfo out of
URLs that end up in logs.
"""

import logging
import sys
import urllib.parse
from logging.handlers import RotatingFileHandler

# Top-level packages whose INFO logs are progress worth seeing on a console.
_VERBOSE_PACKAGES = ("app", "browser", "captcha", "fleet", "mail", "roblox")


def setup_logger() -> logging.Logger:
    """Configure rotating file and console logging. Idempotent."""

    root = logging.getLogger()
    root.setLevel(logging.INFO)

    if not root.handlers:
        formatter = logging.Formatter(
            "%(asctime)s - %(levelname)s - %(message)s "
            "[%(funcName)s:%(lineno)d]"
        )

        file_handler = RotatingFileHandler(
            "roblox_tool.log",
            maxBytes=5 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        root.addHandler(file_handler)

        console_handler = logging.StreamHandler(sys.stdout)
        console_handler.setFormatter(formatter)
        root.addHandler(console_handler)

    return logging.getLogger("roblox_tool")


def setup_console_logging() -> None:
    """Show this project's INFO logs on stderr; keep libraries at WARNING.

    The CLIs do not configure logging by default, which drops every
    logger.info() - the worker's startup banner, captcha pre-solve
    progress, per-step workflow results - so a healthy process looks
    hung. Library loggers stay at WARNING: their per-request INFO logs
    are noise and can carry credentials in URLs. Idempotent.
    """
    logging.basicConfig(
        level=logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stderr,
    )
    for name in _VERBOSE_PACKAGES:
        logging.getLogger(name).setLevel(logging.INFO)


def redact_url(url: str) -> str:
    """Mask any userinfo in a URL so it is safe to log.

    ``redis://:secret@host:6379`` -> ``redis://***@host:6379``. URLs
    without userinfo are returned unchanged; an unparseable URL is
    masked entirely (this runs on error paths and must never raise).
    """
    try:
        parts = urllib.parse.urlsplit(url)
        netloc = parts.netloc
    except ValueError:
        return "***"
    if "@" in netloc:
        parts = parts._replace(netloc="***@" + netloc.rsplit("@", 1)[1])
    return urllib.parse.urlunsplit(parts)


if __name__ == "__main__":
    logger = setup_logger()
    logger.info("Logger initialized successfully.")
    print("Logger test completed.")
