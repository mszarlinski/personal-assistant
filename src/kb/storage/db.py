"""Postgres connections, schema setup and document IDs."""

from importlib import resources
from uuid import UUID, uuid5

import psycopg
from psycopg.rows import dict_row

from kb.settings import Settings

MIGRATION_LOCK = 0x6B62_6D69  # arbitrary application-wide advisory lock key
KB_NAMESPACE = UUID("6f1c2f0e-4a5b-5c8d-9e3f-1b7a2d4c6e80")


def connect(settings: Settings, **options) -> psycopg.Connection:
    """`options` are psycopg connection options, such as `connect_timeout`."""
    return psycopg.connect(settings.database_url, row_factory=dict_row, **options)


def migrate(conn: psycopg.Connection) -> None:
    """Create any missing tables. Safe to run any number of times; never drops anything."""
    sql = resources.files("kb.storage").joinpath("schema.sql").read_text()
    with conn.transaction():
        # Serialises concurrent starters (API and worker); released when the transaction ends.
        conn.execute("select pg_advisory_xact_lock(%s)", (MIGRATION_LOCK,))
        conn.execute(sql)


def document_id(connection: str, source_id: str) -> UUID:
    return uuid5(KB_NAMESPACE, f"{connection}:{source_id}")
