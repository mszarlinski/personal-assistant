"""Acceptance tests for Task 8: permission-checked search."""

import random

import pytest
from psycopg.types.json import Jsonb

from kb.access.private_rules import PrivateRules
from kb.search.index import create_index, project
from kb.search.query import search
from kb.storage.db import connect, document_id
from kb.storage.jobs import Job


@pytest.fixture
def index(os_client, settings):
    create_index(os_client, settings.index_name)
    return settings.index_name


def store_private_rules(conn, entries):
    """Write the rules only: nothing is purged and the index isn't told."""
    rules = PrivateRules.parse("private:\n  files: [" + ", ".join(f'"{e}"' for e in entries) + "]")
    conn.execute(
        "insert into config (kind, body, revision) values ('private', %s, 1)"
        " on conflict (kind) do update set body = excluded.body, revision = config.revision + 1",
        (Jsonb(rules.to_json()),),
    )
    conn.commit()


def add_user(conn, user, groups):
    conn.execute("insert into users values (%s, %s)", (user, f"{user}@example.com"))
    for group in groups:
        conn.execute("insert into memberships values (%s, %s)", (user, group))
    conn.commit()


def add_document(conn, os_client, index, path, text, access, title="Untitled"):
    """Store an indexed document in Postgres and make the index match it."""
    doc = document_id("docs", path)
    conn.execute(
        "insert into documents (id, connection, source_id, title, link, state, access)"
        " values (%s, 'docs', %s, %s, %s, 'indexed', %s)",
        (doc, path, title, "file://" + path, access),
    )
    conn.execute("insert into chunks values (%s, 0, %s)", (doc, text))
    conn.commit()
    project(conn, os_client, index, Job(id=1, kind="project", document_id=doc, attempts=0))
    return str(doc)


def found(results):
    return [r.document_id for r in results]


def test_AT_8_1_revoked_access_takes_effect_on_the_next_search(conn, os_client, index):
    """Goal 1: no leaks. Access revoked in Postgres applies at once, even with a stale index."""
    store_private_rules(conn, [])
    add_user(conn, "ana", ["finance", "staff"])
    add_user(conn, "bruno", ["finance"])
    by_group = add_document(conn, os_client, index, "/corp/a.md", "the budget", ["group:finance"])
    by_list = add_document(conn, os_client, index, "/corp/b.md", "the budget", ["group:staff"])
    assert set(found(search(conn, os_client, index, "ana", "budget"))) == {by_group, by_list}

    conn.execute("delete from memberships where user_id = 'ana' and group_id = 'finance'")
    conn.commit()
    assert found(search(conn, os_client, index, "ana", "budget")) == [by_list]
    assert found(search(conn, os_client, index, "bruno", "budget")) == [by_group]

    conn.execute("update documents set access = '{}', version = version + 1")
    conn.commit()
    assert search(conn, os_client, index, "ana", "budget") == []
    assert search(conn, os_client, index, "bruno", "budget") == []


def test_AT_8_2_a_private_document_is_hidden_before_its_purge(conn, os_client, index):
    """Goal 6: marking a file private hides it on the next search, before anything is purged."""
    store_private_rules(conn, [])
    add_user(conn, "ana", ["staff"])
    secret = add_document(conn, os_client, index, "/corp/hr/a.md", "the budget", ["group:staff"])
    other = add_document(conn, os_client, index, "/corp/b.md", "the budget", ["group:staff"])
    assert set(found(search(conn, os_client, index, "ana", "budget"))) == {secret, other}

    store_private_rules(conn, ["/corp/hr"])
    assert found(search(conn, os_client, index, "ana", "budget")) == [other]


def test_AT_8_3_no_user_sees_a_document_they_should_not(conn, os_client, index):
    """Goal 1: in a randomly generated company with a stale index, search never leaks."""
    rng = random.Random(8)
    groups = ["g0", "g1", "g2", "g3"]
    folders = ["hr", "ops", "law"]
    member_of = {f"u{i}": set(rng.sample(groups, rng.randint(0, 3))) for i in range(6)}
    for user, joined in member_of.items():
        add_user(conn, user, sorted(joined))
    store_private_rules(conn, [])
    documents = {}
    for i in range(24):
        folder = rng.choice(folders)
        allowed = set(rng.sample(groups, rng.randint(0, 3)))
        access = [f"group:{g}" for g in sorted(allowed)]
        doc = add_document(conn, os_client, index, f"/corp/{folder}/{i}.md", f"common {i}", access)
        documents[doc] = {"folder": folder, "indexed_for": allowed, "allowed": allowed}

    # From here on only Postgres changes, so the index is out of date.
    for user in rng.sample(sorted(member_of), 3):
        member_of[user] = set(rng.sample(groups, rng.randint(0, 3)))
        conn.execute("delete from memberships where user_id = %s", (user,))
        for group in sorted(member_of[user]):
            conn.execute("insert into memberships values (%s, %s)", (user, group))
    for doc in rng.sample(sorted(documents), 12):
        documents[doc]["allowed"] = set(rng.sample(groups, rng.randint(0, 2)))
        access = [f"group:{g}" for g in sorted(documents[doc]["allowed"])]
        conn.execute("update documents set access = %s where id = %s", (access, doc))
    store_private_rules(conn, ["/corp/hr"])

    shown = 0
    for user, joined in member_of.items():
        permitted = {
            doc for doc, d in documents.items() if d["allowed"] & joined and d["folder"] != "hr"
        }
        offered = {doc for doc, d in documents.items() if d["indexed_for"] & joined}
        results = found(search(conn, os_client, index, user, "common", limit=50))
        assert len(results) == len(set(results))
        assert set(results) <= permitted
        assert set(results) == permitted & offered
        shown += len(results)
    assert shown > 0


def test_AT_8_4_every_search_is_audited_without_document_content(conn, os_client, index, empty_db):
    """Goal 3: every search leaves an audit record, and the record holds no document content."""
    store_private_rules(conn, [])
    add_user(conn, "ana", ["staff"])
    text, access = "the budget mentions a quokka", ["group:staff"]
    kept = add_document(conn, os_client, index, "/corp/wombat.md", text, access, "Heronbill")
    revoked = add_document(conn, os_client, index, "/corp/b.md", text, access, "Heronbill")
    conn.execute("update documents set access = '{}' where id = %s", (revoked,))
    conn.commit()

    assert found(search(conn, os_client, index, "ana", "budget")) == [kept]
    assert search(conn, os_client, index, "ana", "nothing-matches-this") == []

    with connect(empty_db) as other:  # sees only what was committed
        rows = other.execute("select * from audit order by id").fetchall()
    summary = [
        (r["user_id"], r["query"], [str(d) for d in r["returned"]], r["dropped"]) for r in rows
    ]
    assert summary == [
        ("ana", "budget", [kept], 1),
        ("ana", "nothing-matches-this", [], 0),
    ]
    assert all(r["at"] is not None for r in rows)
    for word in ("quokka", "heronbill", "wombat"):
        assert word not in str(rows).lower()
