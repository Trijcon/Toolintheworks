"""Tests for console logging setup and URL redaction (logger.py)."""

import logging

import pytest

from logger import redact_url, setup_console_logging


@pytest.mark.parametrize("url, expected", [
    ("redis://:s3cret@127.0.0.1:6379/0", "redis://***@127.0.0.1:6379/0"),
    ("http://user:pass@proxy.example:8080", "http://***@proxy.example:8080"),
    ("http://u1967-zone-session-abc:u1967@na.proxy.2captcha.com:2334",
     "http://***@na.proxy.2captcha.com:2334"),
    ("redis://:s3cret@[::1]:6379", "redis://***@[::1]:6379"),
    ("http://a@b@c:secret@host", "http://***@host"),   # the last @ ends the userinfo
    ("redis://127.0.0.1:6379/0", "redis://127.0.0.1:6379/0"),   # nothing to hide
    ("fleet.db", "fleet.db"),
])
def test_redact_url(url, expected):
    assert redact_url(url) == expected
    assert "s3cret" not in redact_url(url) and "secret" not in redact_url(url)


def test_redact_url_masks_an_unparseable_url_instead_of_raising():
    assert "s3cret" not in redact_url("redis://:s3cret@[broken")


@pytest.fixture
def restore_logging():
    """setup_console_logging() touches process-wide logging; undo it after."""
    root = logging.getLogger()
    handlers, root_level = root.handlers[:], root.level
    levels = {name: logging.getLogger(name).level for name in ("fleet", "app", "httpx")}
    root.setLevel(logging.WARNING)
    yield
    for handler in root.handlers[:]:
        if handler not in handlers:
            root.removeHandler(handler)
    root.setLevel(root_level)
    for name, level in levels.items():
        logging.getLogger(name).setLevel(level)


def test_console_logging_shows_project_progress_but_not_library_chatter(restore_logging):
    setup_console_logging()

    # what an operator needs to see: worker banner, job results, pre-solve progress
    assert logging.getLogger("fleet.worker_runner").isEnabledFor(logging.INFO)
    assert logging.getLogger("fleet.worker").isEnabledFor(logging.INFO)
    assert logging.getLogger("app.px").isEnabledFor(logging.INFO)
    # library request logs stay hidden (noise, and credentials can sit in URLs)
    assert not logging.getLogger("httpx").isEnabledFor(logging.INFO)
    assert not logging.getLogger("redis").isEnabledFor(logging.INFO)
    assert not logging.getLogger().isEnabledFor(logging.INFO)
