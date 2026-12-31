"""The job queue. This is the only module that inserts jobs."""

from dataclasses import dataclass
from uuid import UUID

import psycopg
from psycopg.errors import UniqueViolation

RETRY_DELAYS = (5, 30, 120, 600)  # seconds; an ingest job that fails once more has failed for good
MAX_PROJECT_DELAY = 60


@dataclass(frozen=True)
class Job:
    id: int
    kind: str  # 'ingest' or 'project'
    document_id: UUID
    attempts: int  # failures so far


def enqueue(conn: psycopg.Connection, kind: str, document_id: UUID) -> None:
    """Queue a job unless the same job is already queued.

    It is due since the epoch, not since now(), so it can be claimed even if the clock steps back.
    """
    conn.execute(
        "insert into jobs (kind, document_id, run_after) values (%s, %s, 'epoch')"
        " on conflict do nothing",
        (kind, document_id),
    )


def claim(conn: psycopg.Connection, kind: str) -> Job | None:
    """Mark the next due job as running and commit, so no transaction is open while it is done.

    Projections of purged documents go first: a purge must not wait behind a large import.
    """
    order = "(d.state = 'purged') desc, j.id" if kind == "project" else "j.id"
    row = conn.execute(
        "update jobs set state = 'running' where id = ("
        " select j.id from jobs j join documents d on d.id = j.document_id"
        " where j.kind = %s and j.state = 'queued' and j.run_after <= now()"
        f" order by {order} limit 1 for update of j skip locked)"
        " returning id, kind, document_id, attempts",
        (kind,),
    ).fetchone()
    conn.commit()
    return Job(**row) if row else None


def finish(conn: psycopg.Connection, job: Job) -> None:
    with conn.transaction():
        conn.execute("delete from jobs where id = %s", (job.id,))


def retry(conn: psycopg.Connection, job: Job, reason: str) -> None:
    """Queue a failed job again after a delay. Projection never gives up; ingestion does.

    `reason` must be a fixed code, never exception text.
    """
    attempts = job.attempts + 1
    with conn.transaction():
        if job.kind == "ingest" and attempts > len(RETRY_DELAYS):
            _give_up(conn, job, attempts, reason)
            return
        delay = RETRY_DELAYS[min(attempts, len(RETRY_DELAYS)) - 1]
        if job.kind == "project":
            delay = min(delay, MAX_PROJECT_DELAY)
        conn.execute(
            "update jobs set attempts = %s, error = %s,"
            " run_after = now() + make_interval(secs => %s) where id = %s",
            (attempts, reason, delay, job.id),
        )
        _back_to_queue(conn, job.id)


def requeue_running(conn: psycopg.Connection) -> int:
    """Queue the jobs a dead worker left running. Only safe while no worker is running."""
    with conn.transaction():
        rows = conn.execute("select id from jobs where state = 'running' order by id").fetchall()
        for row in rows:
            _back_to_queue(conn, row["id"])
    return len(rows)


def _back_to_queue(conn: psycopg.Connection, job_id: int) -> None:
    """Queue a running job, or delete it if the same job was queued again in the meantime."""
    try:
        with conn.transaction():
            conn.execute("update jobs set state = 'queued' where id = %s", (job_id,))
    except UniqueViolation:
        conn.execute("delete from jobs where id = %s", (job_id,))


def _give_up(conn: psycopg.Connection, job: Job, attempts: int, reason: str) -> None:
    """Mark the job and its document failed. A document that is already indexed stays indexed."""
    document = conn.execute(
        "select state from documents where id = %s for update", (job.document_id,)
    ).fetchone()
    newer = conn.execute(
        "select 1 from jobs where document_id = %s and kind = 'ingest' and state = 'queued'",
        (job.document_id,),
    ).fetchone()
    if newer or document["state"] == "purged":
        conn.execute("delete from jobs where id = %s", (job.id,))
        return
    if document["state"] != "indexed":
        conn.execute(
            "update documents set state = 'failed', reason = %s, version = version + 1"
            " where id = %s",
            (reason, job.document_id),
        )
        enqueue(conn, "project", job.document_id)
    conn.execute(
        "update jobs set state = 'failed', attempts = %s, error = %s where id = %s",
        (attempts, reason, job.id),
    )
