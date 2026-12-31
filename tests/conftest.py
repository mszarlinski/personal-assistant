"""Shared fixtures. Service fixtures are lazy: unit tests need no services."""

import os
from pathlib import Path

import psycopg
import pytest
from opensearchpy import OpenSearch
from opensearchpy.exceptions import OpenSearchException

from kb.db import connect, migrate
from kb.settings import Settings

TEST_DB = "kb_test"
TEST_INDEX = "kb-test"


def _load_dotenv() -> None:
    env = Path(__file__).resolve().parents[1] / ".env"
    if env.is_file():
        for line in env.read_text().splitlines():
            key, sep, value = line.partition("=")
            if sep and not key.lstrip().startswith("#"):
                os.environ.setdefault(key.strip(), value.strip())


_load_dotenv()


@pytest.fixture
def settings(tmp_path) -> Settings:
    pg, os_port = os.environ.get("KB_PG_PORT", "5432"), os.environ.get("KB_OS_PORT", "9200")
    return Settings(
        database_url=f"postgresql://kb:kb@127.0.0.1:{pg}/{TEST_DB}",
        opensearch_url=f"http://127.0.0.1:{os_port}",
        index_name=TEST_INDEX,
        token_secret="test-secret-" + "x" * 32,
        config_dir=tmp_path / "config",
    )


@pytest.fixture
def conn(settings):
    """A migrated, empty kb_test database, recreated for each test."""
    admin_url = settings.database_url.rsplit("/", 1)[0] + "/postgres"
    try:
        with psycopg.connect(admin_url, autocommit=True) as admin:
            admin.execute(f"drop database if exists {TEST_DB} with (force)")
            admin.execute(f"create database {TEST_DB}")
        connection = connect(settings)
    except psycopg.OperationalError as e:
        pytest.fail(f"Postgres is not reachable (docker compose up -d --wait): {e}")
    with connection:
        migrate(connection)
        yield connection


@pytest.fixture
def os_client(settings):
    """OpenSearch client with the kb-test index removed before and after each test."""
    client = OpenSearch(hosts=[settings.opensearch_url])
    try:
        client.indices.delete(index=TEST_INDEX, ignore_unavailable=True)
    except (OpenSearchException, OSError) as e:
        pytest.fail(f"OpenSearch is not reachable (docker compose up -d --wait): {e}")
    yield client
    client.indices.delete(index=TEST_INDEX, ignore_unavailable=True)
    client.close()
