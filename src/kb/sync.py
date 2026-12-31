"""Compare a listing of one connection with the stored documents."""

import logging
from dataclasses import dataclass
from uuid import UUID

import psycopg

from kb.apply import load_company, load_private, purge_documents
from kb.connectors.base import Item, Listing, RetryLater
from kb.connectors.filesystem import FilesystemConnector
from kb.db import document_id
from kb.jobs import enqueue

log = logging.getLogger(__name__)


class UnknownConnection(Exception):
    """The stored company config has no connection of this name."""


@dataclass(frozen=True)
class ScanResult:
    status: str  # 'ok', 'warning', 'error', or 'superseded' if the config changed meanwhile
    added: int
    changed: int
    removed: int


def scan(conn: psycopg.Connection, connection_name: str) -> ScanResult:
    """List a connection and store the differences, queueing the files that need reading.

    Commits, so that no transaction is open while listing.
    """
    company, private = load_company(conn), load_private(conn)
    conn.commit()
    connections = company[0].connections if company else []
    connection = next((c for c in connections if c.name == connection_name), None)
    if connection is None:
        raise UnknownConnection(f"no connection named {connection_name!r} has been applied")

    listing, problem = None, None
    if private is None:
        problem = "private_rules_not_applied"
    else:
        try:
            listing = FilesystemConnector(connection, private[0]).list_items()
        except RetryLater:
            problem = "source_unavailable"
        except Exception as e:  # noqa: BLE001
            # The message may contain a path, so only its type is logged.
            log.error("scan failed: connection=%s error=%s", connection_name, type(e).__name__)
            problem = "internal_error"

    with conn.transaction():
        # Locked until commit, so the listing can't be stored under newer rules.
        if _revision(load_private(conn, lock=True)) != _revision(private) or _revision(
            load_company(conn, lock=True)
        ) != _revision(company):
            return ScanResult("superseded", 0, 0, 0)
        if listing is None:
            _set_status(conn, connection_name, "error", problem)
            return ScanResult("error", 0, 0, 0)
        status, detail = ("warning", "unreadable_items") if listing.unreadable else ("ok", None)
        previous = conn.execute(
            "select status from connections where name = %s", (connection_name,)
        ).fetchone()
        # Files that failed during an outage get another chance when the status changes. Not on
        # every scan: a permanently broken file would then never stay visibly failed.
        retry_failed = previous is not None and previous["status"] != status
        added, changed, removed = _store(conn, connection_name, listing, retry_failed)
        _set_status(conn, connection_name, status, detail)
        return ScanResult(status, added, changed, removed)


def _revision(stored: tuple | None) -> int | None:
    return stored[1] if stored else None


def _set_status(conn: psycopg.Connection, name: str, status: str, detail: str | None) -> None:
    conn.execute(
        "insert into connections (name, status, detail, last_success_at)"
        " values (%(name)s, %(status)s, %(detail)s,"
        " case when %(status)s <> 'error' then now() end)"
        " on conflict (name) do update set status = excluded.status, detail = excluded.detail,"
        " last_success_at = coalesce(excluded.last_success_at, connections.last_success_at)",
        {"name": name, "status": status, "detail": detail},
    )


def _store(
    conn: psycopg.Connection, connection: str, listing: Listing, retry_failed: bool
) -> tuple[int, int, int]:
    """Apply the listing; return how many documents were added, changed and removed."""
    rows = conn.execute(
        "select id, source_id, state, seen_fingerprint, access from documents"
        " where connection = %s order by id for update",
        (connection,),
    ).fetchall()
    stored = {r["id"]: r for r in rows}
    items = {document_id(connection, i.source_id): i for i in listing.items}
    added, changed, reread = 0, 0, []
    for doc, item in items.items():
        old = stored.get(doc)
        if old is None or old["state"] == "purged":
            _add(conn, doc, connection, item)
            if old:
                enqueue(conn, "project", doc)
            added += 1
            reread.append(doc)
            continue
        new_content = item.fingerprint != old["seen_fingerprint"]
        new_access = item.access != old["access"]
        if new_content:
            conn.execute(
                "update documents set seen_fingerprint = %s, modified_at = %s, link = %s"
                " where id = %s",
                (item.fingerprint, item.modified_at, item.link, doc),
            )
            reread.append(doc)
        if new_access:
            conn.execute(
                "update documents set access = %s, version = version + 1 where id = %s",
                (item.access, doc),
            )
            enqueue(conn, "project", doc)
        changed += new_content or new_access

    if retry_failed:
        failed = conn.execute(
            "select document_id from jobs"
            " where kind = 'ingest' and state = 'failed' and document_id = any(%s)",
            (list(items),),
        ).fetchall()
        reread += [r["document_id"] for r in failed]

    # Start afresh: an earlier failure and its delay say nothing about the file as it is now.
    conn.execute(
        "delete from jobs where kind = 'ingest' and state <> 'running' and document_id = any(%s)",
        (reread,),
    )
    for doc in reread:
        enqueue(conn, "ingest", doc)

    removed = [
        r["id"]
        for r in rows
        if r["state"] != "purged"
        and r["id"] not in items
        and not _is_unreadable(r["source_id"], listing.unreadable)
    ]
    purge_documents(conn, removed)
    return added, changed, len(removed)


def _add(conn: psycopg.Connection, doc: UUID, connection: str, item: Item) -> None:
    """Insert a document, or restore a purged one."""
    conn.execute(
        "insert into documents"
        " (id, connection, source_id, link, modified_at, seen_fingerprint, state, access)"
        " values (%s, %s, %s, %s, %s, %s, 'pending', %s)"
        " on conflict (id) do update set source_id = excluded.source_id, link = excluded.link,"
        " modified_at = excluded.modified_at, seen_fingerprint = excluded.seen_fingerprint,"
        " state = 'pending', access = excluded.access, version = documents.version + 1",
        (
            doc,
            connection,
            item.source_id,
            item.link,
            item.modified_at,
            item.fingerprint,
            item.access,
        ),
    )


def _is_unreadable(source_id: str, prefixes: list[str]) -> bool:
    """True at or beneath a place that couldn't be read: a missing file there isn't deleted."""
    return any(source_id == p or source_id.startswith(p.rstrip("/") + "/") for p in prefixes)
