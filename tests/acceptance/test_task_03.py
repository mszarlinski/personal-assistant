"""Acceptance tests for Task 3: company config and applying both configs."""

import pytest
import yaml

from kb.access.apply import apply_company, apply_private, load_private
from kb.access.company import Company
from kb.access.paths import ConfigError
from kb.access.private_rules import PrivateRules
from kb.storage.db import document_id


def private(*files):
    return PrivateRules.parse(yaml.safe_dump({"private": {"files": list(files)}}))


def company(tmp_path, users, access):
    root = tmp_path / "root"
    root.mkdir(exist_ok=True)
    text = yaml.safe_dump(
        {
            "users": users,
            "connections": {"files": [{"name": "docs", "root": str(root), "access": access}]},
        }
    )
    return Company.parse(text, tmp_path)


def add_document(conn, connection, path):
    doc = document_id(connection, path)
    conn.execute(
        "insert into documents (id, connection, source_id, title, link, state, access)"
        " values (%s, %s, %s, 'Secret title', %s, 'indexed', '{group:everyone}')",
        (doc, connection, path, "file://" + path),
    )
    conn.execute("insert into chunks values (%s, 0, 'secret text')", (doc,))
    return doc


def test_AT_3_1_marking_an_indexed_document_private_removes_its_content(conn):
    """Marking later: marking an indexed document private removes its text, title and path."""
    doc = add_document(conn, "docs", "/corp/hr/a.md")
    apply_private(conn, private("/corp/hr"))
    row = conn.execute("select * from documents where id = %s", (doc,)).fetchone()
    assert row["state"] == "purged"
    assert row["source_id"] is None and row["title"] is None and row["link"] is None
    assert row["access"] == []
    left = conn.execute("select count(*) as n from chunks where document_id = %s", (doc,))
    assert left.fetchone()["n"] == 0
    dump = str(conn.execute("select * from documents").fetchall())
    assert "hr" not in dump and "Secret" not in dump


def test_AT_3_2_rejected_private_rules_leave_the_stored_rules_unchanged(conn):
    """Invalid rules file: rejected rules leave the stored rules unchanged."""
    doc = add_document(conn, "docs", "/corp/finance/a.md")
    apply_private(conn, private("/corp/hr"))
    stored, revision = load_private(conn)
    with pytest.raises(ConfigError):
        apply_private(conn, PrivateRules.parse("private: {files: [finance]}"))
    again, same_revision = load_private(conn)
    assert same_revision == revision
    assert again.to_json() == stored.to_json()
    state = conn.execute("select state from documents where id = %s", (doc,)).fetchone()
    assert state["state"] == "indexed"


def test_AT_3_3_unmapped_folder_is_visible_to_nobody_and_most_specific_wins(tmp_path):
    """Filesystem: a file in an unmapped folder is visible to nobody; the most specific wins."""
    users = {"ana": {"email": "ana@example.com", "groups": ["everyone", "finance"]}}
    c = company(tmp_path, users, {"finance": ["finance"], "finance/open": ["everyone"]})
    files = c.connections[0]
    assert files.access_for(f"{files.root}/readme.md") == []
    assert files.access_for(f"{files.root}/other/a.md") == []
    assert files.access_for(f"{files.root}/finance/a.md") == ["group:finance"]
    assert files.access_for(f"{files.root}/finance/open/a.md") == ["group:everyone"]
    assert files.access_for(f"{files.root}/finance-tips/a.md") == []


def test_AT_3_4_removing_a_user_from_a_group_is_stored_without_rereading_documents(conn, tmp_path):
    """Identity and permissions: removing a user from a group is stored at once."""
    bob = {"email": "bob@example.com", "groups": ["finance"]}
    before = {"ana": {"email": "ana@example.com", "groups": ["everyone", "finance"]}, "bob": bob}
    after = {"ana": {"email": "ana@example.com", "groups": ["everyone"]}, "bob": bob}
    access = {".": ["everyone"], "finance": ["finance"]}
    doc = add_document(conn, "docs", str(tmp_path.resolve() / "root" / "a.md"))
    apply_company(conn, company(tmp_path, before, access))
    version = conn.execute("select version from documents where id = %s", (doc,)).fetchone()
    apply_company(conn, company(tmp_path, after, access))
    groups = conn.execute("select group_id from memberships where user_id = 'ana'").fetchall()
    assert [g["group_id"] for g in groups] == ["everyone"]
    row = conn.execute("select version from documents where id = %s", (doc,)).fetchone()
    assert row == version
    ingest = conn.execute("select count(*) as n from jobs where kind = 'ingest'").fetchone()
    assert ingest["n"] == 0
