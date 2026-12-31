"""Settings from environment variables."""

import os
from dataclasses import dataclass
from pathlib import Path

MIN_SECRET_LENGTH = 32


@dataclass(frozen=True)
class Settings:
    database_url: str
    opensearch_url: str
    index_name: str
    token_secret: str
    config_dir: Path


def load_settings() -> Settings:
    def required(name: str) -> str:
        value = os.environ.get(name, "").strip()
        if not value:
            raise ValueError(f"{name} is required")
        return value

    secret = required("KB_TOKEN_SECRET")
    if len(secret) < MIN_SECRET_LENGTH:
        raise ValueError(f"KB_TOKEN_SECRET must be at least {MIN_SECRET_LENGTH} characters")
    return Settings(
        database_url=required("KB_DATABASE_URL"),
        opensearch_url=required("KB_OPENSEARCH_URL"),
        index_name=os.environ.get("KB_INDEX_NAME") or "kb",
        token_secret=secret,
        config_dir=Path(os.environ.get("KB_CONFIG_DIR") or "config"),
    )
