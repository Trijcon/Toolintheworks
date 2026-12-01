
import logging
from logging.handlers import RotatingFileHandler


def setup_logger():
    """Configure rotating file logging."""

    logger = logging.getLogger("roblox_tool")
    logger.setLevel(logging.INFO)

    if not logger.handlers:
        handler = RotatingFileHandler(
            "roblox_tool.log",
            maxBytes=5 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )

        formatter = logging.Formatter(
            "%(asctime)s - %(levelname)s - %(message)s "
            "[%(funcName)s:%(lineno)d]"
        )

        handler.setFormatter(formatter)
        logger.addHandler(handler)

    return logger


if __name__ == "__main__":
    logger = setup_logger()
    logger.info("Logger initialized successfully.")
    print("Logger test completed.")
