"""Acceptance tests for Task 10: the worker and the commands, run as real processes."""

import os
import socket
import subprocess
import sys
import time
from contextlib import contextmanager

import pytest
import yaml
from typer.testing import CliRunner

KB = [sys.executable, "-c", "from kb.cli import app; app()"]
CANARY = "zebra-canary"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def listening(port: int) -> bool:
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) == 0


def until(seconds: float, condition):
    """Wait for a true value and return it; fail after the deadline."""
    deadline = time.monotonic() + seconds
    while not (value := condition()):
        assert time.monotonic() < deadline, f"not reached within {seconds} s"
        time.sleep(0.2)
    return value


class Site:
    """A company with a folder of files, its config files, and the commands that serve it."""

    def __init__(self, settings, folder):
        self.root = folder / "docs"
        self.config = folder / "config"
        self.log = folder / "processes.log"
        self.port = free_port()
        self.root.mkdir()
        self.config.mkdir()
        self.env = {
            **os.environ,
            "KB_DATABASE_URL": settings.database_url,
            "KB_OPENSEARCH_URL": settings.opensearch_url,
            "KB_INDEX_NAME": settings.index_name,
            "KB_TOKEN_SECRET": settings.token_secret,
            "KB_CONFIG_DIR": str(self.config),
            "KB_API_PORT": str(self.port),
        }
        company = {
            "users": {
                "ana": {"email": "ana@example.com", "groups": ["everyone", "finance"]},
                "bruno": {"email": "bruno@example.com", "groups": ["everyone"]},
            },
            "connections": {
                "files": [
                    {
                        "name": "docs",
                        "root": str(self.root),
                        "access": {".": ["everyone"], "finance": ["finance"]},
                    }
                ]
            },
        }
        (self.config / "company.yaml").write_text(yaml.safe_dump(company))

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def set_private(self, *entries):
        rules = {"private": {"files": [str(self.root / e) for e in entries]}}
        (self.config / "private.yaml").write_text(yaml.safe_dump(rules))

    def kb(self, *args, **env) -> str:
        done = subprocess.run(
            [*KB, *args],
            env=self.env | env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert done.returncode == 0, done.stdout + done.stderr
        return done.stdout

    def search(self, user, query) -> str:
        return self.kb("search", query, KB_TOKEN=self.kb("token", user).strip())

    @contextmanager
    def running(self):
        """Create everything, apply both configs, and run the worker and the API meanwhile."""
        self.kb("init")
        self.kb("company", "apply")
        self.kb("private", "apply")
        processes = []
        with self.log.open("w") as log:
            try:
                for name in ("worker", "api"):
                    command = [*KB, name]
                    processes.append(
                        subprocess.Popen(command, env=self.env, stdout=log, stderr=log)
                    )
                until(30, lambda: listening(self.port))
                yield
                assert [p.poll() for p in processes] == [None, None], self.log.read_text()
            finally:
                for p in processes:
                    p.terminate()
                for p in processes:
                    try:
                        p.wait(30)
                    except subprocess.TimeoutExpired:
                        p.kill()
                        p.wait()


@pytest.fixture
def site(conn, os_client, settings, tmp_path):
    return Site(settings, tmp_path.resolve())


def database_text(conn, without=()) -> str:
    """Every row of every table as text."""
    tables = conn.execute(
        "select table_name as name from information_schema.tables where table_schema = 'public'"
    ).fetchall()
    names = {t["name"] for t in tables}
    assert {"documents", "chunks", "jobs", "audit", "config", "connections"} <= names
    rows = [str(conn.execute(f'select * from "{n}"').fetchall()) for n in names - set(without)]
    conn.commit()
    return "\n".join(rows)


def index_text(os_client, settings) -> str:
    os_client.indices.refresh(index=settings.index_name)
    body = {"query": {"match_all": {}}, "size": 10_000}
    return str(os_client.search(index=settings.index_name, body=body))


def queued_ingests(conn) -> int:
    row = conn.execute(
        "select count(*) as n from jobs where kind = 'ingest' and state = 'queued'"
    ).fetchone()
    conn.commit()
    return row["n"]


def test_AT_10_1_a_private_file_leaves_no_trace_anywhere(site, conn, os_client, settings):
    """Goal 6: a file marked private is never read or indexed. Its unique text never appears in
    the database, index, logs or search results."""
    site.write("open.md", "# Open notice\n\nThe pelican brief is public.")
    site.write("hr/planted-name.md", f"# {CANARY}\n\nThe pelican said {CANARY}.")
    site.set_private("hr")
    with site.running():
        until(60, lambda: "Open notice" in site.search("ana", "pelican"))

        for stored in (database_text(conn), index_text(os_client, settings)):
            assert "pelican" in stored
            assert CANARY not in stored and "planted-name" not in stored
        for user in ("ana", "bruno"):
            for query in (CANARY, "pelican", "zebra", "canary", "planted-name"):
                found = site.search(user, query)
                assert CANARY not in found and "planted-name" not in found
        # The audit keeps queries, so from now on the word is there, and only there.
        assert CANARY not in database_text(conn, without=["audit"])
    logs = site.log.read_text()
    assert logs and CANARY not in logs and "planted-name" not in logs


def test_AT_10_2_permissions_hold_when_using_only_the_commands(site):
    """Permissions: the folder mapping decides who sees a local file."""
    site.write("finance/budget.md", "# Budget plan\n\nThe marmot fund holds 12 coins.")
    site.write("menu.md", "# Lunch menu\n\nThe marmot soup is on Monday.")
    site.set_private()
    with site.running():
        until(60, lambda: "Budget plan" in site.search("ana", "marmot"))
        until(60, lambda: "Lunch menu" in site.search("bruno", "marmot"))
        assert "marmot fund" in site.search("ana", "marmot")
        for query in ("marmot", "budget", "coins"):
            found = site.search("bruno", query)
            assert "Budget plan" not in found and "marmot fund" not in found


def test_AT_10_3_marking_private_works_during_a_large_import(site, conn, os_client, settings):
    """Goals 1 and 6: marking an indexed file private hides it immediately and purges it within 2
    minutes, also while the worker is busy."""
    site.write("plan.md", "# Ocelot plan\n\nThe ocelot moves at dawn.")
    site.set_private()
    with site.running():
        until(60, lambda: "Ocelot plan" in site.search("ana", "ocelot"))

        batch = site.config / "batch"  # moved into place at once, so that one scan finds it all
        batch.mkdir()
        for i in range(2000):
            (batch / f"note-{i}.md").write_text(f"# Note {i}\n\nGenerated text {i}.")
        batch.rename(site.root / "batch")
        until(60, lambda: queued_ingests(conn) > 1000)

        site.set_private("plan.md")
        site.kb("private", "apply")
        marked = time.monotonic()
        assert "ocelot" not in site.search("ana", "ocelot").lower()
        assert "ocelot" not in database_text(conn, without=["audit"]).lower()
        until(120, lambda: "ocelot" not in index_text(os_client, settings).lower())
        assert time.monotonic() - marked < 120
        assert queued_ingests(conn) > 0, "the import ended too early to show anything"


def test_AT_10_4_moving_a_file_into_a_private_folder_removes_it(site, conn, os_client, settings):
    """Moving an item into a private folder has the same effect as marking it, once sync sees the
    move."""
    site.write("letter.md", "# Tapir letter\n\nThe tapir writes home.")
    site.write("hr/other.md", "# Other")
    site.set_private("hr")
    with site.running():
        until(60, lambda: "Tapir letter" in site.search("ana", "tapir"))
        (site.root / "letter.md").rename(site.root / "hr" / "letter.md")

        def gone():
            stored = database_text(conn, without=["audit"]) + index_text(os_client, settings)
            return "tapir" not in stored.lower()

        until(60, gone)
        assert "Tapir letter" not in site.search("ana", "tapir")


_opened: list[str] | None = None  # paths opened while recording


def _record(event, args):
    if event == "open" and _opened is not None:
        _opened.append(str(args[0]))


def test_AT_10_5_preview_lists_what_a_sync_would_do_without_opening_a_file(
    settings, tmp_path, monkeypatch
):
    """Preview: a CLI command lists what a sync would index and what it would skip, without
    reading content."""
    global _opened
    from kb.cli import app

    site = Site(settings, tmp_path.resolve())
    for name in ("welcome.md", "finance/budget.txt", "hr/pay.md", "hr/old/pay.txt", "logo.png"):
        site.write(name, "content")
    site.set_private("hr")
    for name, value in site.env.items():
        if name.startswith("KB_"):
            monkeypatch.setenv(name, value)
    # Preview describes the files on disk, so it works with nothing running.
    monkeypatch.setenv("KB_DATABASE_URL", f"postgresql://kb:kb@127.0.0.1:{free_port()}/kb")
    monkeypatch.setenv("KB_OPENSEARCH_URL", f"http://127.0.0.1:{free_port()}")

    sys.addaudithook(_record)  # sees every way of opening a file
    _opened = []
    try:
        result = CliRunner().invoke(app, ["private", "preview"])
        opened = _opened
    finally:
        _opened = None

    assert result.exit_code == 0, result.output
    sections, current = {}, ""  # an unindented line starts a section
    for line in result.output.splitlines():
        if line.strip() and not line[0].isspace():
            current = line.lower()
        sections[current] = sections.get(current, "") + line + "\n"

    def section(word):
        return next(text for heading, text in sections.items() if heading.startswith(word))

    indexed, private = section("would be indexed"), section("private")
    unsupported = section("unsupported")
    assert "welcome.md" in indexed and "budget.txt" in indexed
    assert "pay.md" not in indexed and "pay.txt" not in indexed and "logo.png" not in indexed
    assert "hr/pay.md" in private and "hr/old/pay.txt" in private and "welcome" not in private
    assert "logo.png" in unsupported and "welcome" not in unsupported

    files = {p.name for p in site.root.rglob("*") if p.is_file()}
    assert any(name.endswith("private.yaml") for name in opened)  # the recorder works
    assert not [path for path in opened if os.path.basename(path) in files]
