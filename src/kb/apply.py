"""Store a config in Postgres and update the affected documents in the same transaction."""

from dataclasses import dataclass
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb

from kb.company import Company
from kb.jobs import enqueue
from kb.private_rules import PrivateRules


@dataclass
class ApplyResult:
    revision: int
    purged: int


def _load(conn: psycopg.Connection, kind: str, lock: bool) -> tuple[dict, int] | None:
    sql = "select body, revision from config where kind = %s" + (" for share" if lock else "")
    row = conn.execute(sql, (kind,)).fetchone()
    return (row["body"], row["revision"]) if row else None


def load_private(conn: psycopg.Connection, lock: bool = False) -> tuple[PrivateRules, int] | None:
    stored = _load(conn, "private", lock)
    return (PrivateRules.from_json(stored[0]), stored[1]) if stored else None


def load_company(conn: psycopg.Connection, lock: bool = False) -> tuple[Company, int] | None:
    stored = _load(conn, "company", lock)
    return (Company.from_json(stored[0]), stored[1]) if stored else None


def _store(conn: psycopg.Connection, kind: str, body: dict) -> int:
    """Write the config and raise its revision. The upsert holds the row lock until commit, so
    concurrent applies queue up, even when the row does not exist yet."""
    row = conn.execute(
        "insert into config (kind, body, revision) values (%s, %s, 1)"
        " on conflict (kind) do update set body = excluded.body,"
        " revision = config.revision + 1, applied_at = now() returning revision",
        (kind, Jsonb(body)),
    ).fetchone()
    return row["revision"]


def queue_projection(conn: psycopg.Connection, ids: list[UUID]) -> None:
    for document in ids:
        enqueue(conn, "project", document)


def purge_documents(conn: psycopg.Connection, ids: list[UUID]) -> None:
    """Keep only the id, connection, state and version of each document; drop its content."""
    conn.execute("delete from chunks where document_id = any(%s)", (ids,))
    conn.execute(
        "delete from jobs where kind = 'ingest' and state = 'queued' and document_id = any(%s)",
        (ids,),
    )
    rows = conn.execute(
        "update documents set state = 'purged', source_id = null, title = null, link = null,"
        " modified_at = null, seen_fingerprint = null, reason = null, access = '{}',"
        " version = version + 1 where id = any(%s) and state <> 'purged' returning id",
        (ids,),
    ).fetchall()
    queue_projection(conn, [r["id"] for r in rows])


def apply_private(conn: psycopg.Connection, rules: PrivateRules) -> ApplyResult:
    """Store the rules and purge every document they now cover, in one transaction."""
    with conn.transaction():
        revision = _store(conn, "private", rules.to_json())
        rows = conn.execute(
            "select id, source_id from documents where source_id is not null order by id for update"
        ).fetchall()
        ids = [r["id"] for r in rows if rules.is_private(r["source_id"])]
        purge_documents(conn, ids)
    return ApplyResult(revision, len(ids))


def apply_company(conn: psycopg.Connection, company: Company) -> ApplyResult:
    """Store the config, replace users and memberships, and bring document access up to date."""
    with conn.transaction():
        revision = _store(conn, "company", company.to_json())
        conn.execute("delete from memberships")
        conn.execute("delete from users")
        for name, user in company.users.items():
            conn.execute("insert into users (id, email) values (%s, %s)", (name, user.email))
            for group in user.groups:
                conn.execute("insert into memberships values (%s, %s)", (name, group))
        names = [c.name for c in company.connections]
        conn.execute("delete from connections where name <> all(%s)", (names,))
        by_name = {c.name: c for c in company.connections}
        rows = conn.execute(
            "select id, connection, source_id, access from documents"
            " where state <> 'purged' order by id for update"
        ).fetchall()
        removed = [r["id"] for r in rows if r["connection"] not in by_name]
        purge_documents(conn, removed)
        changed = []
        for r in rows:
            if r["connection"] in by_name:
                access = by_name[r["connection"]].access_for(r["source_id"] or "")
                if access != r["access"]:
                    conn.execute(
                        "update documents set access = %s, version = version + 1 where id = %s",
                        (access, r["id"]),
                    )
                    changed.append(r["id"])
        queue_projection(conn, changed)
    return ApplyResult(revision, len(removed))
