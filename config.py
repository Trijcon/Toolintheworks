
import os
from dotenv import load_dotenv


def get_config():
    """Load project configuration from environment variables."""

    load_dotenv()

    config = {
        "email": os.getenv("ROBLOX_EMAIL"),
        "password": os.getenv("ROBLOX_PASSWORD"),
    }

    missing = [
        key for key, value in config.items()
        if not value
    ]

    if missing:
        raise ValueError(
            f"Missing environment variables: {', '.join(missing)}"
        )

    return config


if __name__ == "__main__":
    config = get_config()
    print("Configuration loaded successfully.")
