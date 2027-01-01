"""Settings from environment variables."""

import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

MIN_SECRET_LENGTH = 32


class SettingsError(ValueError):
    """A setting is missing or wrong. The message names it."""


@dataclass(frozen=True)
class Settings:
    database_url: str
    opensearch_url: str
    index_name: str
    token_secret: str
    config_dir: Path
    api_port: int = 8000


def config_dir() -> Path:
    return Path(os.environ.get("KB_CONFIG_DIR") or "config")


def api_port() -> int:
    value = os.environ.get("KB_API_PORT", "").strip() or "8000"
    if not (value.isascii() and value.isdigit() and 1 <= int(value) <= 65535):
        raise SettingsError("KB_API_PORT must be a number between 1 and 65535")
    return int(value)


def load_settings() -> Settings:
    def required(name: str) -> str:
        value = os.environ.get(name, "").strip()
        if not value:
            raise SettingsError(f"{name} is required")
        return value

    secret = required("KB_TOKEN_SECRET")
    if len(secret) < MIN_SECRET_LENGTH:
        raise SettingsError(f"KB_TOKEN_SECRET must be at least {MIN_SECRET_LENGTH} characters")
    opensearch_url = required("KB_OPENSEARCH_URL")
    try:
        _ = urlsplit(opensearch_url).port
    except ValueError:
        raise SettingsError("KB_OPENSEARCH_URL is not a valid address") from None
    return Settings(
        database_url=required("KB_DATABASE_URL"),
        opensearch_url=opensearch_url,
        index_name=os.environ.get("KB_INDEX_NAME") or "kb",
        token_secret=secret,
        config_dir=config_dir(),
        api_port=api_port(),
    )
