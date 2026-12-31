"""Compare search with a plain Python reference in random companies whose index is out of date.

The reference reads only the Python objects below. It shares no code with the product, so a
mistake there can't hide here.
"""

import json
import random
from dataclasses import dataclass

import pytest

from kb.db import document_id
from kb.jobs import Job
from kb.private_rules import PrivateRules
from kb.projection import create_index, project
from kb.search import search

GROUPS = [f"g{i}" for i in range(5)]
FOLDERS = ["hr", "ops", "law", "lab"]
NAMES = ["plan", "notes", "pay", "todo"]
STATES = ["indexed"] * 6 + ["pending", "skipped", "failed", "purged"]


@dataclass
class Doc:
    folder: str
    name: str
    state: str
    access: set[str]
    offered_to: set[str]  # the access list in the index; empty if the index lacks the document


def random_access(rng, users):
    access = {f"group:{g}" for g in rng.sample(GROUPS, rng.randint(0, 3))}
    return access | {f"user:{u}" for u in rng.sample(users, rng.randint(0, 1))}


def random_rules(rng):
    """Private folders and private file names (in any folder)."""
    return set(rng.sample(FOLDERS, rng.randint(0, 1))), set(rng.sample(NAMES, rng.randint(0, 1)))


def store_memberships(conn, member_of):
    conn.execute("delete from memberships")
    for user, groups in member_of.items():
        for group in groups:
            conn.execute("insert into memberships values (%s, %s)", (user, group))


def store_rules(conn, folders, names):
    entries = [f"/corp/{f}" for f in folders] + [f"**/{n}-*.md" for n in names]
    body = PrivateRules.parse(json.dumps({"private": {"files": entries}})).to_json()
    conn.execute("delete from config")
    conn.execute("insert into config values ('private', %s, 1)", (json.dumps(body),))


def principals(user, member_of):
    return {f"user:{user}"} | {f"group:{g}" for g in member_of[user]}


def permitted(doc, who, private_folders, private_names):
    return (
        doc.state == "indexed"
        and bool(doc.access & who)
        and doc.folder not in private_folders
        and doc.name not in private_names
    )


@pytest.mark.parametrize("seed", range(5))
def test_search_returns_exactly_what_the_reference_allows(conn, os_client, settings, seed):
    rng = random.Random(seed)
    index = settings.index_name
    create_index(os_client, index)

    users = [f"u{i}" for i in range(8)]
    member_of = {u: set(rng.sample(GROUPS, rng.randint(0, 3))) for u in users}
    for user in users:
        conn.execute("insert into users values (%s, %s)", (user, f"{user}@example.com"))
    store_memberships(conn, member_of)
    store_rules(conn, *random_rules(rng))

    docs: dict[str, Doc] = {}
    for i in range(40):
        folder, name, state = rng.choice(FOLDERS), rng.choice(NAMES), rng.choice(STATES)
        access = random_access(rng, users)
        path = f"/corp/{folder}/{name}-{i}.md"
        key = document_id("docs", path)
        conn.execute(
            "insert into documents (id, connection, source_id, title, link, state, access)"
            " values (%s, 'docs', %s, %s, %s, %s, %s)",
            (key, path, f"{name} {i}", f"file://{path}", state, sorted(access)),
        )
        for ordinal in range(rng.randint(1, 3)):
            conn.execute("insert into chunks values (%s, %s, 'common text')", (key, ordinal))
        project(conn, os_client, index, Job(id=1, kind="project", document_id=key, attempts=0))
        offered_to = access if state == "indexed" else set()
        docs[str(key)] = Doc(folder, name, state, access, offered_to)

    # From here on only Postgres changes, so the index is out of date.
    for user in rng.sample(users, 4):
        member_of[user] = set(rng.sample(GROUPS, rng.randint(0, 3)))
    store_memberships(conn, member_of)
    for key in rng.sample(sorted(docs), 15):
        docs[key].access = random_access(rng, users)
        docs[key].state = rng.choice(STATES)
        conn.execute(
            "update documents set access = %s, state = %s, version = version + 1 where id = %s",
            (sorted(docs[key].access), docs[key].state, key),
        )
    private = random_rules(rng)
    store_rules(conn, *private)

    returned = 0
    for user in users:
        who = principals(user, member_of)
        allowed = {key for key, doc in docs.items() if permitted(doc, who, *private)}
        offered = {key for key, doc in docs.items() if doc.offered_to & who}
        results = [r.document_id for r in search(conn, os_client, index, user, "common", 50)]
        assert set(results) - allowed == set()  # a leak
        assert set(results) == allowed & offered
        assert len(results) == len(set(results))
        returned += len(results)
    assert returned > 0
