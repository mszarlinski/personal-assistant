"""The worker: scans folders, reads files and keeps the index up to date, in three lanes.

One supervisor holds a Postgres lock that allows a single worker. When a lane or the lock loses its
database connection, it stops every lane, takes the lock again, puts unfinished jobs back in the
queue and starts new lanes. Nothing ever runs without the lock.
"""

import logging
import threading
from collections.abc import Callable
from contextlib import closing

import psycopg
from opensearchpy import OpenSearch

from kb.access.apply import load_company
from kb.ingest.reader import ingest
from kb.ingest.scan import scan
from kb.search.index import (
    ProjectionError,
    connect_opensearch,
    index_is_current,
    project,
    quiet_opensearch_logs,
    rebuild,
)
from kb.settings import Settings
from kb.storage.db import connect
from kb.storage.jobs import claim, finish, requeue_running, retry

log = logging.getLogger(__name__)

WORKER_LOCK = 0x6B62_776B  # advisory lock key
IDLE = 0.5  # seconds a lane waits when it has nothing to do, or after a failed projection
RESTART_DELAY = 2.0
CONNECT_TIMEOUT = 5

Step = Callable[[psycopg.Connection], bool]  # returns whether to go on at once


class AlreadyRunning(Exception):
    """Another worker holds the lock."""


def run_worker(settings: Settings, stop: threading.Event, scan_interval: float = 10.0) -> None:
    """Work until `stop` is set, and finish the steps in progress before returning.

    Raises if the first start fails, or if another worker is running. Later failures are logged
    and followed by a new attempt.
    """
    quiet_opensearch_logs()
    started = False
    while not stop.is_set():
        try:
            with closing(
                connect(settings, autocommit=True, connect_timeout=CONNECT_TIMEOUT)
            ) as conn:
                _prepare(conn, settings)
                started = True
                log.info("worker_started")
                _run_lanes(conn, settings, stop, scan_interval)
        except Exception as e:
            if not started:
                raise
            log.error("worker_error error=%s", type(e).__name__)
        if not stop.is_set():
            log.warning("worker_restarting")
            stop.wait(RESTART_DELAY)
    log.info("worker_stopped")


def _prepare(conn: psycopg.Connection, settings: Settings) -> None:
    """Take the lock, which lasts as long as the connection, and clean up after a dead worker.

    An index that is missing or outdated is built again: the lanes fill it from the queued jobs.
    """
    taken = conn.execute("select pg_try_advisory_lock(%s) as taken", (WORKER_LOCK,)).fetchone()
    if not taken["taken"]:
        raise AlreadyRunning("another worker is already running")
    with connect_opensearch(settings) as os_client:
        if not index_is_current(os_client, settings.index_name):
            queued = rebuild(conn, os_client, settings.index_name)
            if queued:
                log.info("index_rebuilt documents=%d", queued)
    requeue_running(conn)


def _run_lanes(
    lock: psycopg.Connection, settings: Settings, stop: threading.Event, scan_interval: float
) -> None:
    """Run the lanes until `stop` is set, a lane ends, or the lock's connection is lost (raises)."""
    halt = threading.Event()
    os_client = connect_opensearch(settings)

    def scan_all(conn: psycopg.Connection) -> bool:
        _scan_all(conn, halt)
        halt.wait(scan_interval)
        return True

    def project_next(conn: psycopg.Connection) -> bool:
        return _project_next(conn, os_client, settings.index_name)

    steps = {"scan": scan_all, "project": project_next, "ingest": _ingest_next}
    lanes = [
        threading.Thread(target=_lane, args=(name, step, settings, halt), name=f"kb-{name}")
        for name, step in steps.items()
    ]
    for lane in lanes:
        lane.start()
    try:
        while all(lane.is_alive() for lane in lanes) and not stop.wait(1):
            lock.execute("select 1")
    finally:
        halt.set()
        for lane in lanes:
            lane.join()
        os_client.close()


def _lane(name: str, step: Step, settings: Settings, halt: threading.Event) -> None:
    """Repeat a step until halted. Any error ends the lane, and with it the others."""
    try:
        with closing(connect(settings, connect_timeout=CONNECT_TIMEOUT)) as conn:
            while not halt.is_set():
                if not step(conn):
                    halt.wait(IDLE)
    except Exception as e:  # noqa: BLE001  # the message may quote private data
        log.error("lane_error lane=%s error=%s", name, type(e).__name__)


def _scan_all(conn: psycopg.Connection, halt: threading.Event) -> None:
    """Scan each connection in the stored company config. A failing one doesn't stop the others."""
    try:
        company = load_company(conn)
        conn.commit()
    except Exception as e:  # noqa: BLE001
        _log_scan_error(conn, "-", e)
        return
    for connection in company[0].connections if company else []:
        if halt.is_set():
            return
        try:
            result = scan(conn, connection.name)
        except Exception as e:  # noqa: BLE001
            _log_scan_error(conn, connection.name, e)
            continue
        log.info(
            "scan connection=%s status=%s added=%d changed=%d removed=%d",
            connection.name,
            result.status,
            result.added,
            result.changed,
            result.removed,
        )


def _log_scan_error(conn: psycopg.Connection, name: str, error: Exception) -> None:
    """Log the error and make the connection usable again, or raise if it is lost."""
    if conn.closed:
        raise error
    conn.rollback()
    log.error("scan_error connection=%s error=%s", name, type(error).__name__)


def _project_next(conn: psycopg.Connection, os_client: OpenSearch, index: str) -> bool:
    job = claim(conn, "project")
    if job is None:
        return False
    try:
        project(conn, os_client, index, job)
    except Exception as e:
        if conn.closed:
            raise
        conn.rollback()
        reason = "projection_failed" if isinstance(e, ProjectionError) else "internal_error"
        retry(conn, job, reason)
        log.warning(
            "project_error document=%s reason=%s error=%s",
            job.document_id,
            reason,
            type(e).__name__,
        )
        return False  # OpenSearch may be down: don't rush through the whole queue
    finish(conn, job)
    log.info("project document=%s", job.document_id)
    return True


def _ingest_next(conn: psycopg.Connection) -> bool:
    job = claim(conn, "ingest")
    if job is None:
        return False
    ingest(conn, job)
    # The job is still there, with a reason, if it has to be tried again.
    row = conn.execute(
        "select d.state, coalesce(j.error, d.reason) as reason from documents d"
        " left join jobs j on j.id = %s where d.id = %s",
        (job.id, job.document_id),
    ).fetchone()
    conn.commit()
    log.info("ingest document=%s state=%s reason=%s", job.document_id, row["state"], row["reason"])
    return True
