"""The commands: what they print, and that every expected problem is one line and exit code 1."""

import dataclasses
import os
import signal
import socket

import httpx
import pytest
import yaml
from live_helpers import environment, free_port, process, until
from sync_helpers import execute, query
from typer.testing import CliRunner

import kb.cli
import kb.search.index
from kb.access.apply import apply_private, load_private
from kb.access.private_rules import PrivateRules
from kb.api.tokens import verify
from kb.cli import app
from kb.search.index import create_index, index_is_current
from kb.storage.db import document_id
from kb.worker import WORKER_LOCK


@pytest.fixture
def files(tmp_path, settings):
    """A docs folder and both config files."""
    root = tmp_path.resolve() / "docs"
    for name in ("a.md", "finance/b.txt", "hr/pay.md", "logo.png"):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("content")
    settings.config_dir.mkdir()
    write_company(settings, root)
    write_private(settings, str(root / "hr"))
    return root


def write_company(settings, *roots, groups=("everyone",)):
    files = [
        {"name": r.name, "root": str(r), "access": {".": ["everyone"], "finance": ["finance"]}}
        for r in roots
    ]
    users = {"ana": {"email": "ana@example.com", "groups": list(groups)}}
    doc = {"users": users, "connections": {"files": files}}
    (settings.config_dir / "company.yaml").write_text(yaml.safe_dump(doc))


def write_private(settings, *entries):
    doc = {"private": {"files": list(entries)}}
    (settings.config_dir / "private.yaml").write_text(yaml.safe_dump(doc))


@pytest.fixture
def kb_command(settings, monkeypatch):
    """Runs a command in this process. Checks the exit code; returns everything printed."""
    monkeypatch.delenv("KB_TOKEN", raising=False)
    for name, value in environment(settings).items():
        monkeypatch.setenv(name, value)

    def run(*args, fails=False):
        result = CliRunner().invoke(app, list(args))
        assert result.exit_code == (1 if fails else 0), result.output
        assert result.exception is None or isinstance(result.exception, SystemExit)
        if fails:
            assert len(result.output.strip().splitlines()) == 1, result.output
        return result.output

    return run


def stored_rules(conn):
    return query(conn, "select body, revision from config where kind = 'private'")


# Setup and configs


def test_init_creates_the_tables_and_the_index(empty_db, os_client, settings, kb_command):
    kb_command("init")
    kb_command("init")  # harmless
    assert os_client.indices.exists(index=settings.index_name)
    assert "nothing scanned yet" in kb_command("status").lower()


def test_init_says_that_an_outdated_index_will_be_rebuilt(conn, os_client, settings, kb_command):
    assert "earlier version" not in kb_command("init")
    os_client.indices.put_mapping(index=settings.index_name, body={"_meta": {"version": 1}})
    assert "`kb worker` rebuilds it" in kb_command("init")
    assert not index_is_current(os_client, settings.index_name)


def test_company_apply_stores_the_config_and_prints_warnings(conn, files, kb_command):
    output = kb_command("company", "apply")
    assert "Company config applied" in output
    assert "Warning: group 'finance' named by folder 'finance' of 'docs' has no members" in output
    assert query(conn, "select id from users") == [{"id": "ana"}]


def test_company_apply_reports_removed_documents(conn, files, settings, kb_command, tmp_path):
    kb_command("company", "apply")
    execute(
        conn,
        "insert into documents (id, connection, source_id, state)"
        " values (gen_random_uuid(), 'docs', '/a', 'indexed')",
    )
    other = tmp_path.resolve() / "other"
    (other / "finance").mkdir(parents=True)
    write_company(settings, other)
    assert "1 document purged" in kb_command("company", "apply")


@pytest.mark.parametrize("kind", ["company", "private"])
@pytest.mark.parametrize("content", ["nonsense: [", "private: {files: [relative/path]}", None])
def test_a_rejected_file_changes_nothing(conn, files, settings, kb_command, kind, content):
    kb_command("company", "apply")
    kb_command("private", "apply")
    before = query(conn, "select * from config order by kind")
    path = settings.config_dir / f"{kind}.yaml"
    path.unlink() if content is None else path.write_text(content)
    assert kb_command(kind, "apply", fails=True).startswith("Nothing changed: ")
    assert query(conn, "select * from config order by kind") == before


def test_a_file_that_is_not_text_is_rejected(conn, files, settings, kb_command):
    (settings.config_dir / "private.yaml").write_bytes(b"\xff\xfe")
    assert kb_command("private", "apply", fails=True).startswith("Nothing changed: ")


def test_private_apply_counts_purged_documents_and_names_unused_rules(
    conn, files, settings, kb_command
):
    kb_command("company", "apply")
    path = str(files / "a.md")
    execute(
        conn,
        "insert into documents (id, connection, source_id, state) values (%s, 'docs', %s, 'indexed')",
        document_id("docs", path),
        path,
    )
    write_private(settings, path, str(files / "hr"), "**/*.misspelt")
    output = kb_command("private", "apply")
    assert "1 document purged" in output
    warnings = [line for line in output.splitlines() if line.startswith("Warning")]
    assert len(warnings) == 1 and "**/*.misspelt" in warnings[0]
    rules, _ = load_private(conn)
    conn.commit()
    assert rules.is_private("/x/y.misspelt")  # applied all the same


def test_private_apply_works_before_any_company_config(conn, files, kb_command):
    output = kb_command("private", "apply")
    assert "Private rules applied" in output and "no company config" in output
    assert "matches no file" not in output
    assert stored_rules(conn)


def test_private_apply_says_which_folder_it_could_not_check(
    conn, files, settings, kb_command, tmp_path
):
    other = tmp_path.resolve() / "other"
    other.mkdir()
    write_company(settings, files, other)
    kb_command("company", "apply")
    other.rmdir()
    output = kb_command("private", "apply")
    assert "Private rules applied" in output and "'other' could not be checked" in output
    assert stored_rules(conn)[0]["revision"] == 1


def test_private_apply_mentions_unreadable_subfolders(conn, files, settings, kb_command):
    kb_command("company", "apply")
    (files / "finance").chmod(0)
    try:
        output = kb_command("private", "apply")
    finally:
        (files / "finance").chmod(0o700)
    assert f"{files}/finance could not be checked" in output


# Preview


def test_preview_uses_the_files_on_disk_and_opens_none(
    conn, files, settings, kb_command, monkeypatch
):
    apply_private(conn, PrivateRules([], []))  # the stored rules differ
    (files / "bad\x1b[31m.md").write_text("content")
    opened = []
    real = os.open

    def spy(path, *args, **kwargs):
        opened.append(str(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", spy)
    output = kb_command("private", "preview")
    assert output.splitlines() == [
        "Warning: 1 name with control characters in 'docs' will be skipped",
        "Would be indexed: 2",
        f"  {files}/a.md",
        f"  {files}/finance/b.txt",
        "Private, skipped: 1",
        f"  {files}/hr/pay.md",
        "Unsupported type, skipped: 1",
        f"  {files}/logo.png",
    ]
    assert str(files) in opened  # folders are listed
    assert not [p for p in opened if os.path.isfile(p)]
    assert len(stored_rules(conn)) == 1 and stored_rules(conn)[0]["revision"] == 1


def test_preview_lists_every_type_that_is_read(files, kb_command):
    for name in ("a.docx", "b.PDF", "c.xlsx", "d.doc"):
        (files / name).write_bytes(b"")
    indexed, _, unsupported = kb_command("private", "preview").split("skipped: ")
    assert all(f"{files}/{name}\n" in indexed for name in ("a.docx", "b.PDF", "c.xlsx"))
    assert f"{files}/d.doc\n" in unsupported


def test_preview_needs_only_the_config_files(files, kb_command, monkeypatch):
    for name in ("KB_DATABASE_URL", "KB_OPENSEARCH_URL", "KB_TOKEN_SECRET"):
        monkeypatch.delenv(name)
    assert "Would be indexed: 2" in kb_command("private", "preview")


def test_preview_reports_a_bad_file(files, settings, kb_command):
    write_private(settings, "relative")
    output = kb_command("private", "preview", fails=True)
    assert "private.yaml" in output and "relative" in output


# Tokens, status and rebuild


def test_token_is_only_for_known_users(conn, files, settings, kb_command):
    kb_command("company", "apply")
    assert verify(settings.token_secret, kb_command("token", "ana").strip()) == "ana"
    assert "nobody" in kb_command("token", "nobody", fails=True)


def test_status_shows_connections_documents_and_failures(conn, kb_command):
    execute(conn, "insert into connections values ('docs', 'error', 'source_unavailable', null)")
    for n, state in enumerate(["indexed", "indexed", "failed"]):
        execute(
            conn,
            "insert into documents (id, connection, state) values (%s, 'docs', %s)",
            document_id("docs", str(n)),
            state,
        )
    execute(
        conn,
        "insert into jobs (kind, document_id, state, error)"
        " values ('ingest', %s, 'failed', 'item_unreadable')",
        document_id("docs", "2"),
    )
    output = kb_command("status")
    assert "docs: error (source_unavailable), last success: never" in output
    assert "indexed: 2" in output and "failed: 1" in output
    assert "item_unreadable: 1" in output


def test_rebuild_recreates_the_index_and_queues_every_document(
    conn, os_client, settings, kb_command
):
    create_index(os_client, settings.index_name)
    execute(
        conn,
        "insert into documents (id, connection, state) values (gen_random_uuid(), 'd', 'purged')",
    )
    assert "1 document queued" in kb_command("index", "rebuild")
    assert query(conn, "select kind from jobs") == [{"kind": "project"}]


@pytest.mark.parametrize("command", ["index rebuild", "worker"])
def test_an_index_that_opensearch_refuses_is_one_clear_line(
    conn, os_client, settings, kb_command, monkeypatch, command
):
    create_index(os_client, settings.index_name)
    os_client.indices.put_mapping(index=settings.index_name, body={"_meta": {"version": 1}})
    # What OpenSearch says when it doesn't have the dictionary.
    analysis = {"filter": {"polish": {"type": "hunspell", "locale": "xx_XX"}}}
    monkeypatch.setattr(kb.search.index, "INDEX_BODY", {"settings": {"analysis": analysis}})
    monkeypatch.setattr(signal, "signal", lambda *_: None)  # the worker's would outlive the test
    output = kb_command(*command.split(), fails=True)
    assert "docker compose up -d --wait" in output and "was not changed" in output
    assert os_client.indices.exists(index=settings.index_name)


def test_a_failed_rebuild_says_to_run_it_again(conn, kb_command, monkeypatch):
    monkeypatch.setenv("KB_OPENSEARCH_URL", f"http://127.0.0.1:{free_port()}")
    output = kb_command("index", "rebuild", fails=True)
    assert "kb index rebuild" in output and "again" in output
    assert query(conn, "select * from jobs") == []


# Expected problems


@pytest.mark.parametrize("command", ["init", "status", "token ana", "index rebuild"])
def test_missing_settings_and_stopped_services_are_one_line(
    files, kb_command, monkeypatch, command
):
    monkeypatch.setenv("KB_DATABASE_URL", f"postgresql://kb:kb@127.0.0.1:{free_port()}/kb")
    assert "Postgres" in kb_command(*command.split(), fails=True)
    monkeypatch.delenv("KB_DATABASE_URL")
    assert "KB_DATABASE_URL is required" in kb_command(*command.split(), fails=True)


def test_opensearch_down_is_one_line(conn, kb_command, monkeypatch):
    monkeypatch.setenv("KB_OPENSEARCH_URL", f"http://127.0.0.1:{free_port()}")
    assert "OpenSearch" in kb_command("init", fails=True)


@pytest.mark.parametrize("command", ["status", "company apply", "private apply", "token ana"])
def test_missing_tables_lead_to_init(empty_db, files, kb_command, command):
    assert "kb init" in kb_command(*command.split(), fails=True)


# Search, with a stand-in for the API


@pytest.fixture
def api(monkeypatch):
    """Lets a test choose the API's answer; records the requests."""
    monkeypatch.setenv("KB_TOKEN", "a.b.c")
    answer = {"requests": []}

    def post(url, **kwargs):
        answer["requests"].append((url, kwargs))
        if isinstance(answer["with"], Exception):
            raise answer["with"]
        return answer["with"]

    monkeypatch.setattr(kb.cli.httpx, "post", post)
    return answer


def results(*rows):
    return httpx.Response(200, json={"results": list(rows)})


def test_search_prints_results_without_control_characters(settings, kb_command, api):
    api["with"] = results(
        {
            "title": "Plan\x1b]0;evil\x07",
            "link": "file:///a.md",
            "snippet": "one\n\ttwo \x9b31mred \u2028end",
        }
    )
    output = kb_command("search", "plan")
    assert output.splitlines() == ["Plan ]0;evil", "  file:///a.md", "  one two 31mred end"]
    [(url, sent)] = api["requests"]
    assert url == f"http://127.0.0.1:{settings.api_port}/search"
    assert sent["json"] == {"query": "plan"} and sent["trust_env"] is False
    assert sent["headers"] == {"Authorization": "Bearer a.b.c"}


def test_search_without_results_says_so(kb_command, api):
    api["with"] = results()
    assert kb_command("search", "plan") == "No results.\n"


def test_search_needs_only_a_token_and_the_port(kb_command, api, monkeypatch):
    api["with"] = results()
    for name in ("KB_DATABASE_URL", "KB_OPENSEARCH_URL", "KB_TOKEN_SECRET"):
        monkeypatch.delenv(name)
    kb_command("search", "plan")
    monkeypatch.setenv("KB_API_PORT", "nonsense")
    assert "KB_API_PORT" in kb_command("search", "plan", fails=True)
    monkeypatch.setenv("KB_API_PORT", "8000")
    monkeypatch.delenv("KB_TOKEN")
    assert "KB_TOKEN" in kb_command("search", "plan", fails=True)


@pytest.mark.parametrize(
    "answer, expected",
    [
        (httpx.Response(401, json={"detail": "unauthorized"}), "kb token"),
        (httpx.Response(422, json={"detail": "the query is empty"}), "the query is empty"),
        (httpx.Response(503, json={"detail": "search_unavailable"}), "Postgres"),
        (httpx.Response(500, json={"detail": "internal_error"}), "500"),
        (httpx.Response(200, text="<html>another service</html>"), "KB_API_PORT"),
        (httpx.Response(422, text="other"), "422"),
        (httpx.ConnectError("refused"), "kb api"),
        (httpx.ReadTimeout("slow"), "kb api"),
    ],
)
def test_search_problems_are_one_line(kb_command, api, answer, expected):
    api["with"] = answer
    assert expected in kb_command("search", "plan", fails=True)


@pytest.mark.parametrize("token", ["zażółć", "two\nlines"])
def test_a_garbled_token_is_one_line(kb_command, monkeypatch, token):
    monkeypatch.setenv("KB_TOKEN", token)
    assert "KB_TOKEN" in kb_command("search", "plan", fails=True)


# Running processes


def test_a_second_worker_exits_with_a_message(conn, settings, tmp_path):
    execute(conn, "select pg_advisory_lock(%s)", WORKER_LOCK)
    with process(settings, tmp_path / "log", "worker") as p:
        assert p.wait(20) == 1
    assert (tmp_path / "log").read_text() == "Another worker is already running.\n"


def test_a_worker_that_cannot_start_exits_with_a_message(empty_db, tmp_path):
    down = dataclasses.replace(
        empty_db, database_url=f"postgresql://kb:kb@127.0.0.1:{free_port()}/kb"
    )
    for settings, expected in ((down, "Postgres"), (empty_db, "kb init")):
        log = tmp_path / expected
        with process(settings, log, "worker") as p:
            assert p.wait(20) == 1
        assert expected in log.read_text() and len(log.read_text().splitlines()) == 1


@pytest.mark.parametrize("sign", [signal.SIGINT, signal.SIGTERM])
def test_worker_stops_on_a_signal(conn, os_client, settings, tmp_path, sign):
    log = tmp_path / "log"
    with process(settings, log, "worker") as p:
        until(20, lambda: "worker_started" in log.read_text())
        p.send_signal(sign)
        assert p.wait(5) == 0
    assert "worker_stopped" in log.read_text() and "Traceback" not in log.read_text()


def test_a_worker_stuck_on_a_silent_service_is_ended(conn, settings, tmp_path):
    with socket.create_server(("127.0.0.1", 0)) as silent:
        silent.settimeout(20)
        url = f"http://127.0.0.1:{silent.getsockname()[1]}"
        log = tmp_path / "log"
        with process(dataclasses.replace(settings, opensearch_url=url), log, "worker") as p:
            waiting, _ = silent.accept()
            with waiting:
                p.send_signal(signal.SIGTERM)
                assert p.wait(15) == 1
    assert "kb index rebuild" in log.read_text() and "Traceback" not in log.read_text()


def test_a_taken_api_port_is_one_line(settings, kb_command, monkeypatch):
    with socket.create_server(("127.0.0.1", 0)) as taken:
        monkeypatch.setenv("KB_API_PORT", str(taken.getsockname()[1]))
        assert "KB_API_PORT" in kb_command("api", fails=True)


@pytest.mark.parametrize("sign", [signal.SIGINT, signal.SIGTERM])
def test_the_api_listens_on_this_machine_only_and_stops_on_a_signal(settings, tmp_path, sign):
    settings = dataclasses.replace(settings, api_port=free_port())
    log = tmp_path / "log"
    with process(settings, log, "api") as p:
        until(20, lambda: f"http://127.0.0.1:{settings.api_port}" in log.read_text())
        p.send_signal(sign)
        p.wait(5)
    assert "Traceback" not in log.read_text()


def test_the_api_never_logs_urls(conn, settings, tmp_path):
    """A mistaken GET /search?query=... must not put a query in the log."""
    settings = dataclasses.replace(settings, api_port=free_port())
    log = tmp_path / "log"
    with process(settings, log, "api"):
        url = f"http://127.0.0.1:{settings.api_port}/search?query=zebra-canary"

        def answer():
            try:
                return httpx.get(url, trust_env=False)
            except httpx.ConnectError:
                return None

        assert until(20, answer).status_code == 405
    assert str(settings.api_port) in log.read_text() and "zebra-canary" not in log.read_text()
