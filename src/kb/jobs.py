"""The job queue. This is the only module that inserts jobs."""

from uuid import UUID

import psycopg


def enqueue(conn: psycopg.Connection, kind: str, document_id: UUID) -> None:
    """Queue a job unless the same job is already queued."""
    conn.execute(
        "insert into jobs (kind, document_id) values (%s, %s) on conflict do nothing",
        (kind, document_id),
    )
