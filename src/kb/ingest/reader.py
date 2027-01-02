"""Read one file and store its text, unless it became private in the meantime."""

import logging
import posixpath

import psycopg

from kb.access.apply import load_company, load_private, purge_documents
from kb.connectors.base import ItemGone, ItemPrivate, ItemUnreadable, RetryLater
from kb.connectors.filesystem import FilesystemConnector
from kb.ingest.content import Skip, chunk, parse, supported_type
from kb.storage.jobs import Job, enqueue, finish, retry

log = logging.getLogger(__name__)


def ingest(conn: psycopg.Connection, job: Job) -> None:
    """Do a claimed ingest job, then finish it or queue it again.

    Raises only if the database connection is lost; the job then stays running.
    """
    try:
        _ingest(conn, job)
    except Exception as e:
        if conn.closed:
            raise
        conn.rollback()
        # The message may contain a path, so only its type is logged.
        log.error("ingest failed: document=%s error=%s", job.document_id, type(e).__name__)
        retry(conn, job, "internal_error")


def _ingest(conn: psycopg.Connection, job: Job) -> None:
    document = conn.execute(
        "select connection, source_id, state, version from documents where id = %s",
        (job.document_id,),
    ).fetchone()
    company, private = load_company(conn), load_private(conn)
    conn.commit()  # no transaction is open while reading
    if document["state"] == "purged":
        finish(conn, job)
        return
    connection = company[0].connection(document["connection"]) if company else None
    if connection is None or private is None:
        _leave_to_next_scan(conn, job)
        return

    source_id = document["source_id"]
    state, reason, title, chunks = "indexed", None, None, []
    filename = posixpath.basename(source_id)
    try:
        supported_type(filename)  # before fetching, so that other files are never opened
        data = FilesystemConnector(connection, private[0]).fetch(source_id)
        parsed = parse(filename, data)
        title, chunks = parsed.title, chunk(parsed.text, by_line=parsed.by_line)
    except Skip as e:
        state, reason = "skipped", e.reason
    except ItemPrivate:
        with conn.transaction():
            _lock(conn, job)
            purge_documents(conn, [job.document_id])
            finish(conn, job)
        return
    except ItemGone:
        _leave_to_next_scan(conn, job)
        return
    except ItemUnreadable:
        retry(conn, job, "item_unreadable")
        return
    except RetryLater:
        retry(conn, job, "source_unavailable")
        return

    with conn.transaction():
        # Locked until commit, so the rules can't change between this check and the store.
        private = load_private(conn, lock=True)
        now = _lock(conn, job)
        if now["state"] == "purged":
            finish(conn, job)
        elif private is None:
            _leave_to_next_scan(conn, job)
        elif private[0].is_private(now["source_id"]):
            purge_documents(conn, [job.document_id])
            finish(conn, job)
        elif now["version"] != document["version"]:
            finish(conn, job)
            enqueue(conn, "ingest", job.document_id)
        else:
            conn.execute("delete from chunks where document_id = %s", (job.document_id,))
            conn.cursor().executemany(
                "insert into chunks (document_id, ordinal, text) values (%s, %s, %s)",
                [(job.document_id, i, text) for i, text in enumerate(chunks)],
            )
            conn.execute(
                "update documents set state = %s, reason = %s, title = %s, version = version + 1"
                " where id = %s",
                (state, reason, title, job.document_id),
            )
            enqueue(conn, "project", job.document_id)
            finish(conn, job)


def _lock(conn: psycopg.Connection, job: Job) -> dict:
    return conn.execute(
        "select source_id, state, version from documents where id = %s for update",
        (job.document_id,),
    ).fetchone()


def _leave_to_next_scan(conn: psycopg.Connection, job: Job) -> None:
    """Finish without storing anything, and make the next scan see the file as changed.

    Otherwise a file that is back with the same fingerprint would never be read.
    """
    with conn.transaction():
        conn.execute(
            "update documents set seen_fingerprint = null where id = %s", (job.document_id,)
        )
        finish(conn, job)
