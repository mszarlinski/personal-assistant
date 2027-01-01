"""Acceptance tests for Task 9: tokens and the HTTP API."""

import dataclasses
import logging
import socket

import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

from kb.access.private_rules import PrivateRules
from kb.api.app import create_app
from kb.api.tokens import issue
from kb.search.index import create_index, project
from kb.storage.db import document_id
from kb.storage.jobs import Job

TITLE = "Quarterly Forecast Zanzibar"
PATH = "/corp/finance/zanzibar-plan.md"
QUERY = "budgetquokka"


def closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def world(conn, os_client, settings):
    """ana is in finance and bruno isn't; one finance document is indexed."""
    create_index(os_client, settings.index_name)
    for user, groups in {"ana": ["finance"], "bruno": ["staff"]}.items():
        conn.execute("insert into users values (%s, %s)", (user, f"{user}@example.com"))
        for group in groups:
            conn.execute("insert into memberships values (%s, %s)", (user, group))
    rules = PrivateRules.parse("private:\n  files: []")
    conn.execute("insert into config values ('private', %s, 1)", (Jsonb(rules.to_json()),))
    doc = document_id("docs", PATH)
    conn.execute(
        "insert into documents (id, connection, source_id, title, link, state, access)"
        " values (%s, 'docs', %s, %s, %s, 'indexed', %s)",
        (doc, PATH, TITLE, "file://" + PATH, ["group:finance"]),
    )
    conn.execute("insert into chunks values (%s, 0, %s)", (doc, f"the {QUERY} for next year"))
    conn.commit()
    project(
        conn, os_client, settings.index_name, Job(id=1, kind="project", document_id=doc, attempts=0)
    )
    return str(doc)


def post(client, token, **body):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return client.post("/search", json={"query": QUERY, **body}, headers=headers)


def test_AT_9_1_the_user_cannot_be_chosen_by_request_content(settings, world):
    """The user comes from a signed token, never from a request parameter."""
    client = TestClient(create_app(settings))
    ana, bruno = issue(settings.token_secret, "ana"), issue(settings.token_secret, "bruno")
    assert [r["document_id"] for r in post(client, ana).json()["results"]] == [world]
    assert post(client, bruno).json() == {"results": []}

    # Naming another user in the body, the URL or a header doesn't change whose token counts.
    assert post(client, bruno, user_id="ana").status_code == 422
    other = client.post(
        "/search?user_id=ana&user=ana&sub=ana",
        json={"query": QUERY},
        headers={"Authorization": f"Bearer {bruno}", "X-User": "ana", "X-User-Id": "ana"},
    )
    assert other.status_code == 200 and other.json() == {"results": []}

    # Nothing but a token signed with the secret gets in.
    forged = issue("another-secret-" + "y" * 32, "ana")
    assert post(client, forged).status_code == 401
    assert post(client, None).status_code == 401
    assert post(client, "ana").status_code == 401


def test_AT_9_2_with_postgres_down_search_returns_an_error_and_no_results(settings, world):
    """Postgres is the truth. If it is unavailable, search fails; it never returns unchecked results."""
    broken = dataclasses.replace(
        settings, database_url=f"postgresql://kb:kb@127.0.0.1:{closed_port()}/kb"
    )
    client = TestClient(create_app(broken))
    response = post(client, issue(settings.token_secret, "ana"))
    assert response.status_code == 503
    assert response.json() == {"detail": "search_unavailable"}
    assert world not in response.text


def test_AT_9_3_logs_contain_no_titles_paths_text_or_queries(settings, world, caplog):
    """Logs contain document IDs and reason codes, never titles, paths, text or queries."""
    caplog.set_level(logging.DEBUG)
    ana = issue(settings.token_secret, "ana")
    down = dataclasses.replace(settings, opensearch_url=f"http://127.0.0.1:{closed_port()}")
    for app_settings in (settings, down):
        client = TestClient(create_app(app_settings))
        assert post(client, ana).status_code in (200, 503)
        assert post(client, ana, limit=0).status_code == 422
        assert post(client, ana, user_id=QUERY).status_code == 422
    assert caplog.records
    for secret in (QUERY, TITLE, "Zanzibar", PATH, "zanzibar-plan", "next year"):
        assert secret not in caplog.text
