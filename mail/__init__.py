"""Temp-mail package: mail.tm client, link extraction, and errors."""

from .client import DEFAULT_BASE_URL, MailAccount, MailTmClient, UrllibTransport, extract_links
from .exceptions import MailAccountError, MailError, MailTimeoutError

__all__ = [
    "DEFAULT_BASE_URL",
    "MailAccount",
    "MailTmClient",
    "UrllibTransport",
    "extract_links",
    "MailError",
    "MailAccountError",
    "MailTimeoutError",
]
