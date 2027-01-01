"""Helpers shared by the scan, job and ingest tests."""

import yaml

from kb.access.apply import apply_company, apply_private
from kb.access.company import Company
from kb.access.private_rules import PrivateRules
from kb.connectors.filesystem import FilesystemConnector
from kb.ingest.reader import ingest
from kb.storage.db import document_id
from kb.storage.jobs import claim


def rules(*files):
    return PrivateRules.parse(yaml.safe_dump({"private": {"files": list(files)}}))


def company(root, access=None, name="docs"):
    files = [{"name": name, "root": str(root), "access": access or {".": ["everyone"]}}]
    ana = {"email": "ana@example.com", "groups": ["everyone", "finance"]}
    doc = {"users": {"ana": ana}, "connections": {"files": files}}
    return Company.parse(yaml.safe_dump(doc), root)


def configure(conn, root):
    apply_company(conn, company(root))
    apply_private(conn, rules())
    conn.commit()


def query(conn, sql, *params):
    """Rows of a query, leaving no transaction open."""
    rows = conn.execute(sql, params).fetchall()
    conn.commit()
    return rows


def execute(conn, sql, *params):
    conn.execute(sql, params)
    conn.commit()


def get(conn, path):
    doc = document_id("docs", str(path))
    rows = query(conn, "select * from documents where id = %s", doc)
    return rows[0] if rows else None


def texts(conn, path):
    doc = document_id("docs", str(path))
    rows = query(conn, "select text from chunks where document_id = %s order by ordinal", doc)
    return [r["text"] for r in rows]


def jobs(conn, kind, state="queued"):
    """IDs of the documents with a job of this kind and state."""
    sql = "select document_id from jobs where kind = %s and state = %s order by id"
    return [r["document_id"] for r in query(conn, sql, kind, state)]


def connection_row(conn):
    return query(conn, "select * from connections where name = 'docs'")[0]


def ingest_all(conn):
    while job := claim(conn, "ingest"):
        ingest(conn, job)


def clear_jobs(conn):
    execute(conn, "delete from jobs")


def after(monkeypatch, method, step):
    """Run step() once, right after the connector's method has done its work."""
    real = getattr(FilesystemConnector, method)
    steps = [step]

    def wrapper(self, *args):
        result = real(self, *args)
        if steps:
            steps.pop()()
        return result

    monkeypatch.setattr(FilesystemConnector, method, wrapper)


def failing(monkeypatch, method, error):
    def wrapper(self, *args):
        raise error

    monkeypatch.setattr(FilesystemConnector, method, wrapper)


def fail_for_good(conn):
    """Use up every attempt of the queued ingest jobs."""
    for _ in range(5):
        execute(conn, "update jobs set run_after = now() - interval '1 minute'")
        ingest_all(conn)
