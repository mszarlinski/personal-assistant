"""The job queue. This is the only module that inserts jobs."""

from dataclasses import dataclass
from uuid import UUID

import psycopg


@dataclass(frozen=True)
class Job:
    id: int
    kind: str  # 'ingest' or 'project'
    document_id: UUID
    attempts: int


def enqueue(conn: psycopg.Connection, kind: str, document_id: UUID) -> None:
    """Queue a job unless the same job is already queued."""
    conn.execute(
        "insert into jobs (kind, document_id) values (%s, %s) on conflict do nothing",
        (kind, document_id),
    )
