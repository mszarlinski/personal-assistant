import dataclasses
import logging
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import jwt
import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

import kb.api
from kb.api import create_app
from kb.db import document_id
from kb.jobs import Job
from kb.private_rules import PrivateRules
from kb.projection import create_index, project
from kb.tokens import issue

TITLE = "Quarterly Forecast Zanzibar"
PATH = "/corp/finance/zanzibar-plan.md"
TEXT = "the budgetquokka for next year"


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
    conn.execute("insert into chunks values (%s, 0, %s)", (doc, TEXT))
    conn.execute(
        "insert into connections values ('docs', 'ok', 'fine', '2026-01-02T03:04:05Z'),"
        " ('archive', 'error', 'unreadable', null)"
    )
    conn.commit()
    job = Job(id=1, kind="project", document_id=doc, attempts=0)
    project(conn, os_client, settings.index_name, job)
    return conn


@pytest.fixture
def client(settings, world):
    return TestClient(create_app(settings))


def auth(settings, user="ana") -> dict:
    return {"Authorization": f"Bearer {issue(settings.token_secret, user)}"}


def search(client, headers, **body):
    return client.post("/search", json={"query": "budgetquokka", **body}, headers=headers)


def down(settings, postgres=False, opensearch=False):
    changes = {}
    if postgres:
        changes["database_url"] = f"postgresql://kb:kb@127.0.0.1:{closed_port()}/kb"
    if opensearch:
        changes["opensearch_url"] = f"http://127.0.0.1:{closed_port()}"
    return dataclasses.replace(settings, **changes)


def test_ana_finds_the_finance_document_and_bruno_gets_nothing(client, settings):
    results = search(client, auth(settings)).json()["results"]
    assert len(results) == 1
    assert results[0]["title"] == TITLE
    assert set(results[0]) == {"document_id", "title", "link", "snippet", "connection"}
    assert search(client, auth(settings, "bruno")).json() == {"results": []}


def test_the_limit_applies(client, settings):
    assert len(search(client, auth(settings), limit=1).json()["results"]) == 1


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer nonsense"},
        {"Authorization": "Basic abc"},
        {"Authorization": "Bearer"},
    ],
)
def test_a_missing_or_bad_token_is_a_401(client, headers):
    for response in (search(client, headers), client.get("/connections", headers=headers)):
        assert response.status_code == 401
        assert response.json() == {"detail": "unauthorized"}


def test_an_expired_token_and_a_removed_user_get_the_same_401(client, settings, world):
    expired = jwt.encode(
        {"sub": "ana", "exp": datetime.now(UTC) - timedelta(hours=1)},
        settings.token_secret,
        algorithm="HS256",
    )
    first = search(client, {"Authorization": f"Bearer {expired}"})
    world.execute("delete from users where id = 'ana'")
    world.commit()
    second = search(client, auth(settings))
    third = client.get("/connections", headers=auth(settings))
    assert {r.status_code for r in (first, second, third)} == {401}
    assert first.json() == second.json() == third.json() == {"detail": "unauthorized"}
    assert first.headers["www-authenticate"] == second.headers["www-authenticate"]


@pytest.mark.parametrize(
    "body",
    [
        {"query": ""},
        {"query": "   "},
        {"query": "x" * 501},
        {"query": "x\u0000y"},
        {"query": "ok", "limit": 0},
        {"query": "ok", "limit": 51},
    ],
)
def test_an_invalid_query_is_a_422_with_a_fixed_message(client, settings, body):
    response = client.post("/search", json=body, headers=auth(settings))
    assert response.status_code == 422
    assert set(response.json()) == {"detail"}
    assert isinstance(response.json()["detail"], str)
    assert "xxx" not in response.text


@pytest.mark.parametrize(
    "body",
    [
        {"query": "secretword", "user_id": "bruno"},
        {"query": "secretword", "limit": "secretword"},
        {"query": "secretword", "limit": 2.5},
        {"query": ["secretword"]},
        {"limit": 3},
        ["secretword"],
    ],
)
def test_a_malformed_body_is_a_422_that_echoes_nothing(client, settings, body, caplog):
    caplog.set_level(logging.DEBUG)
    response = client.post("/search", json=body, headers=auth(settings))
    assert response.status_code == 422
    assert response.json() == {"detail": "invalid_request"}
    assert "secretword" not in caplog.text


def test_a_body_that_is_not_json_is_a_422(client, settings):
    response = client.post(
        "/search", content=b"secretword {", headers=auth(settings) | {"content-type": "x/y"}
    )
    assert response.status_code == 422
    assert "secretword" not in response.text


def test_the_connections_are_listed(client, settings):
    response = client.get("/connections", headers=auth(settings))
    assert response.status_code == 200
    assert response.json() == {
        "connections": [
            {"name": "archive", "status": "error", "detail": "unreadable", "last_success_at": None},
            {
                "name": "docs",
                "status": "ok",
                "detail": "fine",
                "last_success_at": "2026-01-02T03:04:05+00:00",
            },
        ]
    }


@pytest.mark.parametrize("which", ["postgres", "opensearch"])
def test_an_outage_gives_503_and_no_results_quickly(settings, world, which):
    app_settings = down(settings, **{which: True})
    client = TestClient(create_app(app_settings))
    started = time.monotonic()
    response = search(client, auth(settings))
    assert time.monotonic() - started < 10
    assert response.status_code == 503
    assert response.json() == {"detail": "search_unavailable"}


def test_unreadable_stored_private_rules_give_503(client, settings, world):
    world.execute("update config set body = '{\"bad\": 1}' where kind = 'private'")
    world.commit()
    response = search(client, auth(settings))
    assert response.status_code == 503
    assert response.json() == {"detail": "search_unavailable"}


def test_connections_with_postgres_down_is_503(settings, world):
    client = TestClient(create_app(down(settings, postgres=True)))
    response = client.get("/connections", headers=auth(settings))
    assert response.status_code == 503
    assert response.json() == {"detail": "unavailable"}


def test_a_connection_is_closed_after_each_request(settings, world, monkeypatch):
    opened = []
    real = kb.api.connect

    def spy(*args, **kwargs):
        opened.append(real(*args, **kwargs))
        return opened[-1]

    monkeypatch.setattr(kb.api, "connect", spy)
    client = TestClient(create_app(settings))
    search(client, auth(settings))
    search(client, auth(settings), limit=0)
    search(client, auth(settings, "nobody"))
    client.get("/connections", headers=auth(settings))
    client.get("/health")
    assert len(opened) == 5
    assert all(c.closed for c in opened)


def test_health_reports_both_services(client, settings, world):
    response = client.get("/health")
    assert (response.status_code, response.json()) == (200, {"postgres": True, "opensearch": True})
    for which, expected in (
        ("postgres", {"postgres": False, "opensearch": True}),
        ("opensearch", {"postgres": True, "opensearch": False}),
    ):
        broken = TestClient(create_app(down(settings, **{which: True})))
        started = time.monotonic()
        response = broken.get("/health")
        assert time.monotonic() - started < 10
        assert (response.status_code, response.json()) == (503, expected)


def test_the_interactive_docs_are_off(client):
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404


def test_an_unexpected_error_is_a_plain_500_and_the_log_has_only_the_type(
    settings, world, monkeypatch, caplog
):
    def explode(*args):
        raise RuntimeError("secretword")

    monkeypatch.setattr(kb.api, "search", explode)
    caplog.set_level(logging.DEBUG)
    response = search(TestClient(create_app(settings)), auth(settings))
    assert response.status_code == 500
    assert response.json() == {"detail": "internal_error"}
    assert "secretword" not in response.text + caplog.text
    assert "RuntimeError" in caplog.text


def test_the_opensearch_loggers_stay_quiet_whatever_the_root_level(settings, world, caplog):
    caplog.set_level(logging.DEBUG)
    client = TestClient(create_app(settings))
    assert search(client, auth(settings)).status_code == 200
    outage = search(TestClient(create_app(down(settings, opensearch=True))), auth(settings))
    assert outage.status_code == 503
    for name in ("opensearch", "opensearchpy", "opensearchpy.trace"):
        assert logging.getLogger(name).getEffectiveLevel() >= logging.WARNING
    assert "budgetquokka" not in caplog.text
    assert not [r for r in caplog.records if r.name.startswith("opensearch")]


def test_logs_during_searches_hold_no_query_title_or_path(settings, world, caplog):
    caplog.set_level(logging.DEBUG)
    for app_settings in (settings, down(settings, opensearch=True), down(settings, postgres=True)):
        client = TestClient(create_app(app_settings))
        search(client, auth(settings))
        search(client, auth(settings), query="x" * 501)
    for private in ("budgetquokka", "Zanzibar", "zanzibar-plan", "/corp", "next year"):
        assert private not in caplog.text


def test_the_api_does_not_leave_a_transaction_open(settings, world):
    client = TestClient(create_app(settings))
    search(client, auth(settings))
    with psycopg.connect(settings.database_url) as other:
        busy = other.execute(
            "select count(*) from pg_stat_activity"
            " where datname = current_database() and pid <> pg_backend_pid()"
            " and state like 'idle in transaction%%' and usename = 'kb'"
            " and query not like '%%pg_stat_activity%%'"
        ).fetchone()[0]
    assert busy == 0


def test_a_stuck_query_times_out_instead_of_taking_every_thread(settings, world):
    client = TestClient(create_app(settings))
    headers = auth(settings)
    with psycopg.connect(settings.database_url) as locker:
        locker.execute("lock table memberships in access exclusive mode")
        started = time.monotonic()
        with ThreadPoolExecutor(max_workers=50) as pool:
            searches = [pool.submit(search, client, headers) for _ in range(45)]
            health = pool.submit(client.get, "/health")
            codes = [f.result().status_code for f in searches]
            health = health.result()
        assert time.monotonic() - started < 10
        locker.rollback()
    assert codes == [503] * 45
    assert (health.status_code, health.json()) == (200, {"postgres": True, "opensearch": True})


def test_parallel_searches_do_not_overflow_the_opensearch_pool(settings, world, caplog):
    client = TestClient(create_app(settings))
    headers = auth(settings)
    with ThreadPoolExecutor(max_workers=40) as pool:
        codes = [
            f.result().status_code
            for f in [pool.submit(search, client, headers) for _ in range(80)]
        ]
    assert codes == [200] * 80
    assert "pool is full" not in caplog.text
