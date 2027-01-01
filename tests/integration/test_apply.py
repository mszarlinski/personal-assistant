from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest
import yaml

from kb.access.apply import (
    apply_company,
    apply_private,
    load_company,
    load_private,
    purge_documents,
    queue_projection,
)
from kb.access.company import Company
from kb.access.paths import ConfigError
from kb.access.private_rules import PrivateRules
from kb.storage.db import connect, document_id
from kb.storage.jobs import enqueue

USERS = {
    "ana": {"email": "ana@example.com", "groups": ["everyone", "finance"]},
    "bruno": {"email": "bruno@example.com", "groups": ["everyone"]},
}


def rules(*files):
    return PrivateRules.parse(yaml.safe_dump({"private": {"files": list(files)}}))


def company(tmp_path, access, users=USERS, names=("docs",)):
    files = []
    for name in names:
        (tmp_path / name).mkdir(exist_ok=True)
        files.append({"name": name, "root": name, "access": access})
    doc = {"users": users, "connections": {"files": files}}
    return Company.parse(yaml.safe_dump(doc), tmp_path)


def add_document(conn, connection, path, state="indexed", access=("group:everyone",)):
    doc = document_id(connection, path)
    conn.execute(
        "insert into documents (id, connection, source_id, title, link, modified_at,"
        " seen_fingerprint, reason, state, access)"
        " values (%s, %s, %s, 'Title', 'file:///x', now(), 'fp', 'why', %s, %s)",
        (doc, connection, path, state, list(access)),
    )
    conn.execute("insert into chunks values (%s, 0, 'text'), (%s, 1, 'more')", (doc, doc))
    return doc


def get(conn, doc):
    return conn.execute("select * from documents where id = %s", (doc,)).fetchone()


def queued(conn, kind):
    rows = conn.execute(
        "select document_id from jobs where kind = %s and state = 'queued' order by id", (kind,)
    ).fetchall()
    return [r["document_id"] for r in rows]


def chunks(conn, doc):
    sql = "select count(*) as n from chunks where document_id = %s"
    return conn.execute(sql, (doc,)).fetchone()["n"]


@pytest.fixture
def indexed_doc(conn):
    return add_document(conn, "docs", "/c/hr/a.md")


def test_enqueue_does_nothing_for_a_job_already_queued(conn, indexed_doc):
    enqueue(conn, "project", indexed_doc)
    enqueue(conn, "project", indexed_doc)
    enqueue(conn, "ingest", indexed_doc)
    assert queued(conn, "project") == [indexed_doc]
    assert queued(conn, "ingest") == [indexed_doc]


def test_private_apply_purges_in_the_same_transaction(conn, indexed_doc):
    conn.execute("insert into jobs (kind, document_id) values ('ingest', %s)", (indexed_doc,))
    result = apply_private(conn, rules("/c/hr"))
    row = get(conn, indexed_doc)
    assert (result.revision, result.purged) == (1, 1)
    assert row["state"] == "purged" and row["version"] == 2
    for column in ("source_id", "title", "link", "modified_at", "seen_fingerprint", "reason"):
        assert row[column] is None
    assert row["access"] == []
    assert chunks(conn, indexed_doc) == 0
    assert queued(conn, "project") == [indexed_doc] and queued(conn, "ingest") == []


def test_private_apply_checks_documents_in_any_state(conn):
    docs = {s: add_document(conn, "docs", f"/c/hr/{s}.md", state=s) for s in ("pending", "failed")}
    docs["skipped"] = add_document(conn, "docs", "/c/hr/s.md", state="skipped")
    keep = add_document(conn, "docs", "/c/open/a.md")
    assert apply_private(conn, rules("/c/hr")).purged == 3
    assert all(get(conn, d)["state"] == "purged" for d in docs.values())
    assert get(conn, keep)["state"] == "indexed"


def test_private_apply_twice_touches_nothing_more(conn, indexed_doc):
    apply_private(conn, rules("/c/hr"))
    result = apply_private(conn, rules("/c/hr"))
    assert (result.revision, result.purged) == (2, 0)
    assert get(conn, indexed_doc)["version"] == 2


def test_unmarking_restores_nothing(conn, indexed_doc):
    apply_private(conn, rules("/c/hr"))
    apply_private(conn, rules())
    assert get(conn, indexed_doc)["state"] == "purged"


def test_private_apply_failure_rolls_everything_back(conn, indexed_doc, monkeypatch):
    def boom(conn, ids):
        raise RuntimeError("boom")

    monkeypatch.setattr("kb.access.apply.queue_projection", boom)
    with pytest.raises(RuntimeError):
        apply_private(conn, rules("/c/hr"))
    assert load_private(conn) is None
    assert get(conn, indexed_doc)["state"] == "indexed"
    assert chunks(conn, indexed_doc) == 2


def test_stored_private_rules_round_trip(conn):
    assert load_private(conn) is None
    apply_private(conn, rules("/c/hr", "**/*.secret.md"))
    loaded, revision = load_private(conn, lock=True)
    assert revision == 1
    assert loaded.is_private("/c/hr/a.md") and loaded.is_private("/x/a.secret.md")
    assert not loaded.is_private("/c/open/a.md")


def test_malformed_stored_private_rules_are_an_error(conn):
    conn.execute("insert into config values ('private', '{\"files\": 3}', 1)")
    with pytest.raises(ConfigError):
        load_private(conn)


def test_company_apply_changes_access_without_reingesting(conn, tmp_path):
    path = str(tmp_path.resolve() / "docs" / "a.md")
    doc = add_document(conn, "docs", path)
    result = apply_company(conn, company(tmp_path, {".": ["finance"]}))
    row = get(conn, doc)
    assert (result.revision, result.purged) == (1, 0)
    assert row["access"] == ["group:finance"] and row["version"] == 2
    assert queued(conn, "project") == [doc] and queued(conn, "ingest") == []
    assert chunks(conn, doc) == 2 and row["state"] == "indexed"


def test_company_apply_unchanged_leaves_documents_alone(conn, tmp_path):
    doc = add_document(conn, "docs", str(tmp_path.resolve() / "docs" / "a.md"))
    apply_company(conn, company(tmp_path, {".": ["everyone"]}))
    result = apply_company(conn, company(tmp_path, {".": ["everyone"]}))
    assert result.revision == 2
    assert get(conn, doc)["version"] == 1
    assert queued(conn, "project") == []


def test_company_apply_replaces_users_and_memberships(conn, tmp_path):
    apply_company(conn, company(tmp_path, {".": ["everyone"]}))
    users = {"bruno": {"email": "ana@example.com", "groups": ["finance"]}}
    apply_company(conn, company(tmp_path, {".": ["finance"]}, users=users))
    assert conn.execute("select id, email from users").fetchall() == [
        {"id": "bruno", "email": "ana@example.com"}
    ]
    assert conn.execute("select user_id, group_id from memberships").fetchall() == [
        {"user_id": "bruno", "group_id": "finance"}
    ]


def test_company_apply_does_not_create_connection_rows(conn, tmp_path):
    apply_company(conn, company(tmp_path, {".": ["everyone"]}))
    assert conn.execute("select * from connections").fetchall() == []


def test_removed_connection_is_purged(conn, tmp_path):
    conn.execute("insert into connections (name, status) values ('docs', 'ok'), ('gone', 'ok')")
    keep = add_document(conn, "docs", str(tmp_path.resolve() / "docs" / "a.md"))
    gone = add_document(conn, "gone", "/elsewhere/a.md")
    result = apply_company(conn, company(tmp_path, {".": ["everyone"]}))
    assert result.purged == 1
    assert get(conn, gone)["state"] == "purged" and get(conn, gone)["source_id"] is None
    assert chunks(conn, gone) == 0 and get(conn, keep)["state"] == "indexed"
    assert conn.execute("select name from connections").fetchall() == [{"name": "docs"}]
    assert queued(conn, "project") == [gone]


def test_company_apply_failure_rolls_everything_back(conn, tmp_path, monkeypatch):
    apply_company(conn, company(tmp_path, {".": ["everyone"]}))
    doc = add_document(conn, "docs", str(tmp_path.resolve() / "docs" / "a.md"))

    def boom(conn, ids):
        raise RuntimeError("boom")

    monkeypatch.setattr("kb.access.apply.queue_projection", boom)
    with pytest.raises(RuntimeError):
        users = {"zed": {"email": "zed@example.com", "groups": ["finance"]}}
        apply_company(conn, company(tmp_path, {".": ["finance"]}, users=users))
    stored, revision = load_company(conn)
    assert revision == 1 and stored.connections[0].access == {".": ["everyone"]}
    assert sorted(r["id"] for r in conn.execute("select id from users").fetchall()) == [
        "ana",
        "bruno",
    ]
    assert get(conn, doc)["access"] == ["group:everyone"]


def test_stored_company_round_trip(conn, tmp_path):
    assert load_company(conn) is None
    original = company(tmp_path, {".": ["everyone"], "finance": ["finance"]})
    apply_company(conn, original)
    loaded, revision = load_company(conn, lock=True)
    assert revision == 1 and loaded == original


def test_malformed_stored_company_is_an_error(conn):
    conn.execute("insert into config values ('company', '{}', 1)")
    with pytest.raises(ConfigError):
        load_company(conn)


def test_purge_documents_ignores_purged_and_empty_lists(conn, indexed_doc):
    purge_documents(conn, [])
    purge_documents(conn, [indexed_doc])
    purge_documents(conn, [indexed_doc])
    assert get(conn, indexed_doc)["version"] == 2
    assert queued(conn, "project") == [indexed_doc]


def test_queue_projection_does_not_duplicate(conn, indexed_doc):
    queue_projection(conn, [indexed_doc])
    queue_projection(conn, [indexed_doc])
    assert queued(conn, "project") == [indexed_doc]


def test_concurrent_first_applies_serialise(empty_db, conn):
    """Two applies racing to create the same config row both succeed, one after the other."""
    del conn  # only creates the schema

    def run(i):
        with connect(empty_db) as c:
            return apply_private(c, rules(f"/c/hr{i}")).revision

    with ThreadPoolExecutor(2) as pool:
        revisions = sorted(pool.map(run, range(2)))
    assert revisions == [1, 2]


def test_lock_true_reads_wait_for_a_writer_and_plain_reads_do_not(empty_db, conn):
    apply_private(conn, rules("/c/hr"))
    with connect(empty_db) as writer:
        writer.execute("select * from config where kind = 'private' for update")
        assert load_private(conn)[1] == 1
        conn.execute("set lock_timeout = '200ms'")
        with pytest.raises(psycopg.errors.LockNotAvailable):
            load_private(conn, lock=True)
        conn.rollback()


def test_removing_the_last_member_of_a_group_is_applied(conn, tmp_path):
    both = {"ana": {"email": "ana@example.com", "groups": ["everyone", "finance"]}}
    ana = {"ana": {"email": "ana@example.com", "groups": ["everyone"]}}
    access = {".": ["everyone"], "finance": ["finance"]}
    doc = add_document(conn, "docs", str(tmp_path.resolve() / "docs" / "finance" / "a.md"))
    apply_company(conn, company(tmp_path, access, users=both))
    assert get(conn, doc)["access"] == ["group:finance"]
    updated = company(tmp_path, access, users=ana)
    assert updated.warnings
    apply_company(conn, updated)
    assert get(conn, doc)["access"] == ["group:finance"]
    groups = conn.execute("select group_id from memberships").fetchall()
    assert [g["group_id"] for g in groups] == ["everyone"]
