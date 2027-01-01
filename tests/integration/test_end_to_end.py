"""The real worker and API as processes, over a temporary folder, used through the commands."""

import dataclasses
import socket

import pytest
import yaml
from live_helpers import environment, free_port, process, until
from sync_helpers import query
from typer.testing import CliRunner

from kb.cli import app
from kb.search.index import index_contents


class Live:
    def __init__(self, conn, os_client, settings, root, log):
        self.conn, self.os_client, self.settings = conn, os_client, settings
        self.root, self.log = root, log

    def write(self, name, text):
        (self.root / name).parent.mkdir(parents=True, exist_ok=True)
        (self.root / name).write_text(text)

    def kb(self, *args, **env):
        result = CliRunner().invoke(app, list(args), env=environment(self.settings, **env))
        assert result.exit_code == 0, result.output
        return result.output

    def search(self, user, text):
        return self.kb("search", text, KB_TOKEN=self.kb("token", user).strip())

    def set_private(self, *names):
        doc = {"private": {"files": [str(self.root / n) for n in names]}}
        (self.settings.config_dir / "private.yaml").write_text(yaml.safe_dump(doc))
        return self.kb("private", "apply")

    def index(self):
        return str(index_contents(self.os_client, self.settings.index_name))

    def tables(self):
        names = query(
            self.conn, "select tablename as name from pg_tables where schemaname = 'public'"
        )
        return {n["name"]: str(query(self.conn, f"select * from {n['name']}")) for n in names}


@pytest.fixture
def live(conn, os_client, settings, tmp_path):
    settings = dataclasses.replace(settings, api_port=free_port())
    root = tmp_path.resolve() / "docs"
    site = Live(conn, os_client, settings, root, tmp_path / "log")
    site.write("welcome.md", "# Welcome\n\nThe heron greets everyone.")
    site.write("finance/budget.md", "# Budget\n\nThe heron has 12 coins.")
    site.write("hr/planted.md", "# zebra-canary\n\nThe heron saw a zebra-canary.")
    users = {
        "ana": {"email": "ana@example.com", "groups": ["everyone", "finance"]},
        "bruno": {"email": "bruno@example.com", "groups": ["everyone"]},
    }
    access = {".": ["everyone"], "finance": ["finance"]}
    files = [{"name": "docs", "root": str(root), "access": access}]
    settings.config_dir.mkdir()
    (settings.config_dir / "company.yaml").write_text(
        yaml.safe_dump({"users": users, "connections": {"files": files}})
    )
    site.kb("init")
    site.kb("company", "apply")
    site.set_private("hr")

    def listening():
        with socket.socket() as s:
            return s.connect_ex(("127.0.0.1", settings.api_port)) == 0

    with process(settings, site.log, "worker"), process(settings, site.log, "api"):
        until(20, listening)
        until(30, lambda: {"Welcome", "Budget"} <= set(site.search("ana", "heron").split()))
        yield site


def test_a_private_file_is_found_nowhere(live):
    assert not [name for name, rows in live.tables().items() if "zebra" in rows]
    assert "heron" in live.index() and "zebra" not in live.index()
    for user in ("ana", "bruno"):
        for text in ("zebra-canary", "heron", "planted"):
            assert "zebra" not in live.search(user, text)
    # Only the record of who searched for what now holds the word.
    assert [name for name, rows in live.tables().items() if "zebra" in rows] == ["audit"]
    log = live.log.read_text()
    assert "worker_started" in log
    assert not [word for word in ("zebra", "planted", "heron", str(live.root)) if word in log]


def test_only_the_finance_group_finds_the_finance_file(live):
    assert "12 coins" in live.search("ana", "coins")
    assert live.search("bruno", "coins") == "No results.\n"
    assert "Welcome" in live.search("bruno", "heron")


def test_marking_a_file_private_hides_it_at_once_and_purges_it(live):
    assert "1 document purged" in live.set_private("hr", "welcome.md")
    assert live.search("ana", "greets") == "No results.\n"
    until(10, lambda: "greets" not in live.index())
    assert "greets" not in str(live.tables()["chunks"])


def test_moving_a_file_into_a_private_folder_removes_it(live):
    (live.root / "welcome.md").rename(live.root / "hr" / "welcome.md")
    until(30, lambda: live.search("ana", "greets") == "No results.\n")
    until(10, lambda: "greets" not in live.index())


def test_an_edit_becomes_searchable(live):
    live.write("welcome.md", "# Welcome\n\nThe kingfisher greets everyone.")
    until(30, lambda: "Welcome" in live.search("bruno", "kingfisher"))
    until(10, lambda: live.search("bruno", "heron") == "No results.\n")
