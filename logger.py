"""Application-wide logging setup.

setup_logger() attaches a rotating file handler (roblox_tool.log) and a
console handler to the root logger, so every module logging through
logging.getLogger(__name__) lands in both places. Never log credentials,
authentication cookies, or secrets.
"""

import logging
import sys
from logging.handlers import RotatingFileHandler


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


if __name__ == "__main__":
    logger = setup_logger()
    logger.info("Logger initialized successfully.")
    print("Logger test completed.")
