"""Shared fixtures. Service fixtures are lazy: unit tests need no services."""

import os
from pathlib import Path

import psycopg
import pytest
from opensearchpy import OpenSearch
from opensearchpy.exceptions import OpenSearchException
from service_guard import ServiceMismatch, verify_ports

from kb.settings import Settings
from kb.storage.db import connect, migrate


def _load_dotenv() -> None:
    env = Path(__file__).resolve().parents[1] / ".env"
    if env.is_file():
        for line in env.read_text().splitlines():
            key, sep, value = line.partition("=")
            if sep and not key.lstrip().startswith("#"):
                os.environ.setdefault(key.strip(), value.strip())


_load_dotenv()
os.environ.pop("KB_MODEL_URL", None)  # tests run without the model unless they set it themselves

# KB_TEST_SUFFIX lets several checkouts run tests at once, each with its own database and index.
SUFFIX = os.environ.get("KB_TEST_SUFFIX", "")
TEST_DB = f"kb_test{SUFFIX}"
TEST_INDEX = f"kb-test{SUFFIX}"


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


@pytest.fixture(scope="session")
def verified_services():
    """Fail unless the configured ports are this project's Compose services (checked once)."""
    pg, os_port = (
        int(os.environ.get("KB_PG_PORT", "5432")),
        int(os.environ.get("KB_OS_PORT", "9200")),
    )
    try:
        verify_ports(pg, os_port)
    except ServiceMismatch as e:
        pytest.fail(str(e), pytrace=False)


@pytest.fixture
def empty_db(settings, verified_services):
    """Settings pointing at a freshly recreated, empty kb_test database."""
    admin_url = settings.database_url.rsplit("/", 1)[0] + "/postgres"
    try:
        with psycopg.connect(admin_url, autocommit=True) as admin:
            admin.execute(f"drop database if exists {TEST_DB} with (force)")
            admin.execute(f"create database {TEST_DB}")
    except psycopg.OperationalError as e:
        pytest.fail(f"Postgres is not reachable (docker compose up -d --wait): {e}")
    return settings


@pytest.fixture
def conn(empty_db):
    """A migrated, empty kb_test database, recreated for each test."""
    with connect(empty_db) as connection:
        migrate(connection)
        yield connection


@pytest.fixture
def os_client(settings, verified_services):
    """OpenSearch client with the kb-test index removed before and after each test."""
    client = OpenSearch(hosts=[settings.opensearch_url])
    try:
        client.indices.delete(index=TEST_INDEX, ignore_unavailable=True)
    except (OpenSearchException, OSError) as e:
        pytest.fail(f"OpenSearch is not reachable (docker compose up -d --wait): {e}")
    yield client
    client.indices.delete(index=TEST_INDEX, ignore_unavailable=True)
    client.close()
