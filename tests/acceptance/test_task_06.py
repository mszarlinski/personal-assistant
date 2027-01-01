"""Acceptance tests for Task 6: sync, jobs and ingestion."""

import pytest
import yaml

from kb.access.apply import apply_company, apply_private
from kb.access.company import Company
from kb.access.private_rules import PrivateRules
from kb.connectors.filesystem import FilesystemConnector
from kb.ingest.reader import ingest
from kb.ingest.scan import scan
from kb.storage.db import connect, document_id
from kb.storage.jobs import claim, requeue_running


class WorkerDied(BaseException):
    """Stands for a killed process: ordinary error handling must not catch it."""


@pytest.fixture
def root(tmp_path):
    folder = tmp_path.resolve() / "docs"
    folder.mkdir()
    for name in ("a", "b", "c"):
        (folder / f"{name}.md").write_text(f"# Title {name}\n\nText of {name}.")
    return folder


def private(*files):
    return PrivateRules.parse(yaml.safe_dump({"private": {"files": list(files)}}))


def set_up(conn, root, rules=()):
    text = yaml.safe_dump(
        {
            "users": {"ana": {"email": "ana@example.com", "groups": ["everyone"]}},
            "connections": {
                "files": [{"name": "docs", "root": str(root), "access": {".": ["everyone"]}}]
            },
        }
    )
    apply_company(conn, Company.parse(text, root))
    if rules is not None:
        apply_private(conn, private(*rules))
    conn.commit()


def ingest_all(conn):
    while job := claim(conn, "ingest"):
        ingest(conn, job)


def documents(conn):
    """Everything stored about each document, with its text, keyed by path."""
    rows = conn.execute(
        "select d.id, source_id, title, link, modified_at, state, reason, access,"
        " array(select text from chunks where document_id = d.id order by ordinal) as texts"
        " from documents d order by d.id"
    ).fetchall()
    conn.commit()
    return {r["source_id"]: r for r in rows}


def test_AT_6_1_nothing_is_indexed_until_private_rules_have_been_applied(conn, root):
    """Invalid rules file: if no rules have ever been applied, nothing is indexed."""
    set_up(conn, root, rules=None)
    assert scan(conn, "docs").status == "error"
    ingest_all(conn)
    assert documents(conn) == {}

    apply_private(conn, private())
    assert scan(conn, "docs").status == "ok"
    ingest_all(conn)
    assert [d["state"] for d in documents(conn).values()] == ["indexed"] * 3


def test_AT_6_2_a_file_marked_private_while_being_read_is_never_stored(
    conn, settings, root, monkeypatch
):
    """Checked before reading: the worker checks the rules again before storing."""
    (root / "a.md").write_text("# zebra-canary\n\nzebra-canary")
    set_up(conn, root)
    scan(conn, "docs")
    real_fetch = FilesystemConnector.fetch
    read = []

    def fetch(self, source_id):
        data = real_fetch(self, source_id)
        if source_id.endswith("/a.md"):
            read.append(data)
            with connect(settings) as owner:
                owner.execute("set lock_timeout = '5s'")
                apply_private(owner, private(str(root / "a.md")))
        return data

    monkeypatch.setattr(FilesystemConnector, "fetch", fetch)
    ingest_all(conn)
    assert read and b"zebra-canary" in read[0]
    row = conn.execute(
        "select * from documents where id = %s", (document_id("docs", str(root / "a.md")),)
    ).fetchone()
    assert row["state"] == "purged" and row["source_id"] is None
    for table in ("documents", "chunks", "jobs", "connections"):
        dump = str(conn.execute(f"select * from {table}").fetchall())
        assert "zebra-canary" not in dump and "a.md" not in dump
    others = [d["state"] for path, d in documents(conn).items() if path]
    assert others == ["indexed"] * 2


@pytest.mark.parametrize("stage", ["listing", "claimed", "reading"])
def test_AT_6_3_work_left_by_a_dead_worker_completes_like_a_clean_sync(
    conn, settings, root, monkeypatch, stage
):
    """Goal 2: kill the worker mid-sync, restart it, and the result matches a clean sync."""
    set_up(conn, root)
    scan(conn, "docs")
    ingest_all(conn)
    clean = documents(conn)
    assert [d["state"] for d in clean.values()] == ["indexed"] * 3
    conn.execute("truncate documents, connections cascade")
    conn.commit()

    def die(*args):
        raise WorkerDied

    with connect(settings) as worker, monkeypatch.context() as patch:
        if stage == "listing":
            patch.setattr(FilesystemConnector, "list_items", die)
            with pytest.raises(WorkerDied):
                scan(worker, "docs")
        else:
            scan(worker, "docs")
            ingest(worker, claim(worker, "ingest"))
            job = claim(worker, "ingest")
            assert job is not None
            if stage == "reading":
                patch.setattr(FilesystemConnector, "fetch", die)
                with pytest.raises(WorkerDied):
                    ingest(worker, job)
        worker.close()  # a killed process commits nothing more

    requeue_running(conn)
    scan(conn, "docs")
    ingest_all(conn)
    assert documents(conn) == clean
    left = conn.execute("select count(*) as n from jobs where kind = 'ingest'").fetchone()
    assert left["n"] == 0


def test_AT_6_4_one_bad_file_does_not_stop_the_others(conn, root):
    """Sync: one bad file never blocks a sync."""
    (root / "a.md").write_bytes(b"\xff\xfe\x00bad")
    (root / "b.md").chmod(0)
    set_up(conn, root)
    try:
        assert scan(conn, "docs").status == "ok"
        ingest_all(conn)
    finally:
        (root / "b.md").chmod(0o600)
    found = documents(conn)
    assert found[str(root / "a.md")]["state"] == "skipped"
    assert found[str(root / "a.md")]["reason"] == "not_text"
    assert found[str(root / "b.md")]["state"] != "indexed"
    assert found[str(root / "c.md")]["state"] == "indexed"
    assert found[str(root / "c.md")]["texts"]


def test_AT_6_5_an_unmounted_folder_does_not_purge_documents(conn, root):
    """Filesystem: a missing root is a connection error, so an unmounted disk doesn't purge."""
    set_up(conn, root)
    scan(conn, "docs")
    ingest_all(conn)
    before = documents(conn)
    root.rename(root.with_name("unmounted"))
    assert scan(conn, "docs").status == "error"
    assert documents(conn) == before
    root.with_name("unmounted").rename(root)
    assert scan(conn, "docs").status == "ok"
    assert documents(conn) == before
