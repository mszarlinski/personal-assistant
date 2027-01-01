"""Compare search with a plain Python reference in random companies whose index is out of date.

The reference reads only the Python objects below. It shares no code with the product, so a
mistake there can't hide here.
"""

import json
import random
from dataclasses import dataclass, replace

import pytest

from kb.access.private_rules import PrivateRules
from kb.search.index import create_index, project
from kb.search.query import search
from kb.storage.db import document_id
from kb.storage.jobs import Job

SEEDS = range(5)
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


def blocked_by(doc, who, private_folders, private_names):
    """The checks that keep the document from the user; empty if the user may see it."""
    checks = {
        "state": doc.state != "indexed",
        "access": not doc.access & who,
        "private": doc.folder in private_folders or doc.name in private_names,
    }
    return {name for name, blocks in checks.items() if blocks}


@dataclass
class Company:
    member_of: dict[str, set[str]]
    docs: dict[str, Doc]  # by path
    private: tuple[set[str], set[str]]


def random_company(seed):
    """A company as the index saw it, and the same company after changes the index missed."""
    rng = random.Random(seed)
    users = [f"u{i}" for i in range(8)]
    before = Company(
        {u: set(rng.sample(GROUPS, rng.randint(0, 3))) for u in users}, {}, random_rules(rng)
    )
    for i in range(40):
        folder, name, state = rng.choice(FOLDERS), rng.choice(NAMES), rng.choice(STATES)
        access = random_access(rng, users)
        offered_to = access if state == "indexed" else set()
        path = f"/corp/{folder}/{name}-{i}.md"
        before.docs[path] = Doc(folder, name, state, access, offered_to)

    after = Company(dict(before.member_of), dict(before.docs), random_rules(rng))
    for user in rng.sample(users, 4):
        after.member_of[user] = set(rng.sample(GROUPS, rng.randint(0, 3)))
    for path in rng.sample(sorted(after.docs), 15):
        after.docs[path] = replace(
            after.docs[path], access=random_access(rng, users), state=rng.choice(STATES)
        )
    return before, after


def test_every_check_is_needed_in_some_company():
    """Otherwise the test below could pass although search skips a check."""
    only_blocker = set()
    for seed in SEEDS:
        _, company = random_company(seed)
        for user in company.member_of:
            who = principals(user, company.member_of)
            for doc in company.docs.values():
                blockers = blocked_by(doc, who, *company.private)
                if doc.offered_to & who and len(blockers) == 1:
                    only_blocker |= blockers
    assert only_blocker == {"state", "access", "private"}


@pytest.mark.parametrize("seed", SEEDS)
def test_search_returns_exactly_what_the_reference_allows(conn, os_client, settings, seed):
    before, after = random_company(seed)
    index = settings.index_name
    create_index(os_client, index)
    for user in before.member_of:
        conn.execute("insert into users values (%s, %s)", (user, f"{user}@example.com"))
    store_memberships(conn, before.member_of)
    store_rules(conn, *before.private)
    paths = {}  # document ID -> path
    for path, doc in before.docs.items():
        key = document_id("docs", path)
        paths[str(key)] = path
        conn.execute(
            "insert into documents (id, connection, source_id, title, link, state, access)"
            " values (%s, 'docs', %s, 'Title', %s, %s, %s)",
            (key, path, f"file://{path}", doc.state, sorted(doc.access)),
        )
        for ordinal in range(2):
            conn.execute("insert into chunks values (%s, %s, 'common text')", (key, ordinal))
        project(conn, os_client, index, Job(id=1, kind="project", document_id=key, attempts=0))

    # From here on only Postgres changes, so the index is out of date.
    store_memberships(conn, after.member_of)
    store_rules(conn, *after.private)
    for key, path in paths.items():
        doc = after.docs[path]
        conn.execute(
            "update documents set access = %s, state = %s, version = version + 1 where id = %s",
            (sorted(doc.access), doc.state, key),
        )

    returned = 0
    for user in after.member_of:
        who = principals(user, after.member_of)
        allowed = {p for p, d in after.docs.items() if not blocked_by(d, who, *after.private)}
        offered = {p for p, d in after.docs.items() if d.offered_to & who}
        found = search(conn, os_client, index, user, "common", 50)
        results = [paths[r.document_id] for r in found]
        assert set(results) - allowed == set()  # a leak
        assert set(results) == allowed & offered
        assert len(results) == len(set(results))
        returned += len(results)
    assert returned > 0
