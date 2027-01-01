"""Task 1 acceptance tests: project skeleton with running services."""

import json
import os
import subprocess
import sys
from pathlib import Path

from kb.storage.db import document_id, migrate

REPO = Path(__file__).resolve().parents[2]
ACCEPT = REPO / "scripts" / "accept"


def test_AT_1_1_services_healthy_and_loopback_only(conn, os_client):
    """Postgres and OpenSearch are healthy and listen only on 127.0.0.1 (Global Constraints)."""
    out = subprocess.run(
        ["docker", "compose", "ps", "--format", "json"],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    rows = json.loads(out) if out.startswith("[") else [json.loads(x) for x in out.splitlines()]
    services = {r["Service"]: r for r in rows}
    assert {"postgres", "opensearch"} <= services.keys(), f"services running: {list(services)}"
    for name in ("postgres", "opensearch"):
        row = services[name]
        assert row["Health"] == "healthy", f"{name} health is {row['Health']!r}"
        publishers = [p for p in row["Publishers"] or [] if p.get("PublishedPort")]
        assert publishers, f"{name} publishes no port"
        for p in publishers:
            assert p["URL"] == "127.0.0.1", f"{name} port {p['PublishedPort']} bound to {p['URL']}"
    assert conn.execute("select 1 as one").fetchone()["one"] == 1
    assert os_client.info()["version"]["number"].startswith("3.")


def test_AT_1_2_setting_up_twice_loses_no_data(conn):
    """Sync: replays are harmless. Running setup again keeps every stored row."""
    doc = document_id("files", "/a/b.md")
    conn.execute(
        "insert into documents (id, connection, source_id, state) values (%s, 'files', %s, 'indexed')",
        (doc, "/a/b.md"),
    )
    conn.execute("insert into chunks (document_id, ordinal, text) values (%s, 0, 'hello')", (doc,))
    conn.execute("insert into users (id, email) values ('ana', 'ana@example.test')")
    conn.commit()
    migrate(conn)
    migrate(conn)
    assert conn.execute("select count(*) n from documents").fetchone()["n"] == 1
    assert conn.execute("select text from chunks").fetchone()["text"] == "hello"
    assert conn.execute("select count(*) n from users").fetchone()["n"] == 1


# --- AT-1.3: scripts/accept, exercised against throwaway git repositories -------------------

PASSING = "def test_AT_1_1_ok():\n    assert True\n"
GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.test",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.test",
}


def _git(repo, *args):
    env = {**os.environ, **GIT_ENV}
    subprocess.run(["git", *args], cwd=repo, env=env, check=True, capture_output=True)


def _repo(tmp_path, source=PASSING, tag=True):
    tmp_path.mkdir(parents=True)
    _git(tmp_path, "init", "-q", "-b", "main")
    f = tmp_path / "tests" / "acceptance" / "test_task_01.py"
    f.parent.mkdir(parents=True)
    f.write_text(source)
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "lock")
    if tag:
        _git(tmp_path, "tag", "accept-01")
    return f


def _accept(repo, n="1"):
    env = {**os.environ, "KB_ACCEPT_PYTHON": sys.executable}
    return subprocess.run(
        [sys.executable, str(ACCEPT), n],
        check=False,
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    )


def test_AT_1_3_accept_script_guards_the_locked_tests(tmp_path):
    """Acceptance loop: scripts/accept fails when a locked file was edited or a test is skipped."""
    cases = {}

    # Baseline: untouched locked file passes.
    f = _repo(tmp_path / "ok")
    ok = _accept(tmp_path / "ok")
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert "PASS AT-1.1" in ok.stdout

    # Uncommitted edit to the locked file.
    f.write_text(PASSING + "\n# weakened\n")
    cases["uncommitted edit"] = _accept(tmp_path / "ok")

    # Committed edit without moving the tag.
    _git(tmp_path / "ok", "commit", "-q", "-am", "edit")
    cases["committed edit"] = _accept(tmp_path / "ok")

    # A skipped test, properly locked.
    skip = "import pytest\n@pytest.mark.skip\ndef test_AT_1_1_s():\n    pass\n"
    _repo(tmp_path / "skip", skip)
    cases["skipped test"] = _accept(tmp_path / "skip")

    # An xfailed test.
    xf = "import pytest\n@pytest.mark.xfail\ndef test_AT_1_1_x():\n    assert False\n"
    _repo(tmp_path / "xfail", xf)
    cases["xfailed test"] = _accept(tmp_path / "xfail")

    # A failing test.
    _repo(tmp_path / "fail", "def test_AT_1_1_f():\n    assert False\n")
    cases["failing test"] = _accept(tmp_path / "fail")

    # A file with no tests.
    _repo(tmp_path / "empty", "x = 1\n")
    cases["no tests"] = _accept(tmp_path / "empty")

    # Missing tag, and a missing file for an earlier-than-N task.
    _repo(tmp_path / "notag", tag=False)
    cases["missing tag"] = _accept(tmp_path / "notag")
    _repo(tmp_path / "two")
    cases["missing task 2 file"] = _accept(tmp_path / "two", "2")

    for name, result in cases.items():
        assert result.returncode != 0, f"{name} should fail:\n{result.stdout}{result.stderr}"
    assert "differs from tag" in cases["uncommitted edit"].stdout
    assert "differs from tag" in cases["committed edit"].stdout
    assert "SKIP" in cases["skipped test"].stdout
    assert "SKIP" in cases["xfailed test"].stdout
    assert "missing tag" in cases["missing tag"].stdout
    assert "test_task_02" in cases["missing task 2 file"].stdout
