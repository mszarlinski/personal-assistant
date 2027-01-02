"""The worker: three lanes under one lock, and one way to recover."""

import dataclasses
import logging
import threading
import time

import pytest
from live_helpers import Proxy, proxied, until, worker
from sync_helpers import company, configure, execute, get, jobs, query, rules

from kb.access.apply import apply_company, apply_private
from kb.connectors.filesystem import FilesystemConnector
from kb.search.index import create_index, index_contents
from kb.storage.db import connect, document_id
from kb.storage.jobs import claim, enqueue
from kb.worker import WORKER_LOCK, AlreadyRunning, run_worker


@pytest.fixture
def root(tmp_path):
    folder = tmp_path.resolve() / "docs"
    folder.mkdir()
    (folder / "a.md").write_text("# A\n\nFirst text.")
    (folder / "b.md").write_text("# B\n\nSecond text.")
    return folder


@pytest.fixture
def site(conn, os_client, settings, root, caplog):
    """Both configs are applied; nothing is running yet."""
    caplog.set_level(logging.INFO, "kb")
    create_index(os_client, settings.index_name)
    configure(conn, root)
    return settings


@pytest.fixture
def indexed(os_client, settings):
    """A function returning the indexed texts."""
    return lambda: {text for _, _, text, _ in index_contents(os_client, settings.index_name)}


def port_of(url):
    return int(url.rpartition(":")[2].partition("/")[0])


def through(settings, proxy, field):
    """The settings, with one service reached through the proxy."""
    url = getattr(settings, field)
    return dataclasses.replace(
        settings, **{field: url.replace(f":{port_of(url)}", f":{proxy.port}")}
    )


def starts(caplog):
    return caplog.messages.count("worker_started")


def lock_holder(conn):
    """Process ID of the session holding the worker's lock."""
    rows = query(
        conn,
        "select pid from pg_locks where locktype = 'advisory' and granted and objid = %s"
        " and database = (select oid from pg_database where datname = current_database())",
        WORKER_LOCK,
    )
    return rows[0]["pid"] if rows else None


def test_files_are_indexed_and_purged(conn, site, root, indexed):
    with worker(site):
        until(20, lambda: len(indexed()) == 2)
        (root / "a.md").unlink()
        until(20, lambda: indexed() == {"# B\n\nSecond text."})
    assert query(conn, "select * from jobs") == []


def test_projection_continues_while_ingest_is_stuck(conn, site, root, indexed, monkeypatch):
    stuck, release = threading.Event(), threading.Event()
    real = FilesystemConnector.fetch

    def fetch(self, source_id):
        if source_id.endswith("/slow.md"):
            stuck.set()
            assert release.wait(60)
        return real(self, source_id)

    monkeypatch.setattr(FilesystemConnector, "fetch", fetch)
    with worker(site):
        try:
            until(20, lambda: len(indexed()) == 2)
            (root / "slow.md").write_text("slow")
            assert stuck.wait(20)
            apply_private(conn, rules(str(root / "a.md")))
            until(5, lambda: indexed() == {"# B\n\nSecond text."})
            assert not release.is_set()
        finally:
            release.set()


def test_second_worker_refuses_to_start(site, indexed):
    with worker(site):
        until(20, lambda: len(indexed()) == 2)
        with pytest.raises(AlreadyRunning, match="already running"):
            run_worker(site, threading.Event())


def test_leftover_running_job_is_picked_up(conn, site, root, indexed):
    with worker(site):
        until(20, lambda: len(indexed()) == 2)
    (root / "a.md").write_text("new text")
    enqueue(conn, "ingest", document_id("docs", str(root / "a.md")))
    conn.commit()
    assert claim(conn, "ingest") and jobs(conn, "ingest", "running")  # its worker died here
    with worker(site, scan_interval=60):
        until(20, lambda: "new text" in indexed())
    assert jobs(conn, "ingest", "running") == []


def test_an_outdated_index_is_rebuilt_once_and_logged(os_client, site, indexed, caplog):
    def rebuilds():
        return [m for m in caplog.messages if m.startswith("index_rebuilt")]

    with worker(site):
        until(20, lambda: len(indexed()) == 2)
    assert rebuilds() == []
    os_client.indices.put_mapping(index=site.index_name, body={"_meta": {"version": 1}})
    for _ in range(2):
        with worker(site):
            until(20, lambda: len(indexed()) == 2)
    assert rebuilds() == ["index_rebuilt documents=2"]


def test_a_deleted_index_is_filled_again_at_the_start(os_client, site, indexed):
    with worker(site):
        until(20, lambda: len(indexed()) == 2)
    os_client.indices.delete(index=site.index_name)
    with worker(site):
        until(20, lambda: os_client.indices.exists(index=site.index_name) and len(indexed()) == 2)


def test_nothing_happens_before_a_company_is_applied(conn, os_client, settings, caplog):
    caplog.set_level(logging.INFO, "kb")
    with worker(settings):
        until(20, lambda: starts(caplog))
        time.sleep(1)  # a few rounds of every lane
    assert caplog.messages == ["worker_started", "worker_stopped"]


def test_one_failing_connection_does_not_stop_the_others(conn, site, root, tmp_path, indexed):
    other = tmp_path.resolve() / "another"
    other.mkdir()
    both = company(root)
    both.connections.insert(0, company(other, name="another").connections[0])
    apply_company(conn, both)
    conn.commit()
    other.rmdir()
    with worker(site):
        until(20, lambda: len(indexed()) == 2)
    status = {r["name"]: r["status"] for r in query(conn, "select name, status from connections")}
    assert status == {"another": "error", "docs": "ok"}


def test_an_unexpected_scan_error_is_logged_without_its_message(
    conn, site, root, tmp_path, indexed, monkeypatch, caplog
):
    other = tmp_path.resolve() / "another"
    other.mkdir()
    both = company(root)
    both.connections.insert(0, company(other, name="another").connections[0])
    apply_company(conn, both)
    conn.commit()
    import kb.worker

    real = kb.worker.scan

    def scan(conn, name):
        if name == "another":
            conn.execute("select 1")
            raise RuntimeError("zebra-canary")
        return real(conn, name)

    monkeypatch.setattr(kb.worker, "scan", scan)
    with worker(site):
        until(20, lambda: len(indexed()) == 2)
    assert "RuntimeError" in caplog.text and "zebra-canary" not in caplog.text
    assert starts(caplog) == 1


def test_worker_survives_a_postgres_outage(site, root, indexed, caplog):
    with proxied(port_of(site.database_url)) as proxy, worker(through(site, proxy, "database_url")):
        until(20, lambda: len(indexed()) == 2)
        proxy.stop()
        (root / "a.md").write_text("after the outage")
        until(20, lambda: any("worker_restarting" in m for m in caplog.messages))
        time.sleep(3)  # long enough for a failed attempt to reconnect
        assert "after the outage" not in indexed()
        proxy.start()
        until(30, lambda: "after the outage" in indexed())


def test_worker_survives_an_opensearch_outage(conn, site, root, indexed, caplog):
    with (
        proxied(port_of(site.opensearch_url)) as proxy,
        worker(through(site, proxy, "opensearch_url")),
    ):
        until(20, lambda: len(indexed()) == 2)
        proxy.stop()
        (root / "a.md").write_text("after the outage")
        doc = document_id("docs", str(root / "a.md"))
        error = "select error from jobs where document_id = %s and kind = 'project'"
        until(20, lambda: [r["error"] for r in query(conn, error, doc)] == ["projection_failed"])
        assert get(conn, root / "a.md")["state"] == "indexed"  # the other lanes carry on
        proxy.start()
        until(30, lambda: "after the outage" in indexed())
    assert starts(caplog) == 1  # only retries, no restart


@pytest.mark.parametrize("victim", ["lock", "lanes"])
def test_a_lost_connection_restarts_everything(conn, site, root, indexed, caplog, victim):
    with worker(site):
        until(20, lambda: len(indexed()) == 2)
        holder = lock_holder(conn)
        compare = "=" if victim == "lock" else "<>"
        execute(
            conn,
            "select pg_terminate_backend(pid) from pg_stat_activity"
            f" where datname = current_database() and pid <> pg_backend_pid() and pid {compare} %s",
            holder,
        )
        until(20, lambda: starts(caplog) == 2)
        (root / "a.md").write_text("after the restart")
        until(20, lambda: "after the restart" in indexed())
        assert lock_holder(conn) != holder


def test_nothing_runs_while_another_session_holds_the_lock(conn, site, root, indexed, caplog):
    with proxied(port_of(site.database_url)) as proxy, worker(through(site, proxy, "database_url")):
        until(20, lambda: len(indexed()) == 2)
        proxy.stop()
        with connect(site, autocommit=True) as other:
            until(
                20,
                lambda: other.execute(
                    "select pg_try_advisory_lock(%s) as ok", (WORKER_LOCK,)
                ).fetchone()["ok"],
            )
            (root / "a.md").write_text("new text")
            proxy.start()
            until(20, lambda: any("AlreadyRunning" in m for m in caplog.messages))
            time.sleep(1)
            assert get(conn, root / "a.md")["version"] == 2  # as first indexed
            assert starts(caplog) == 1
        until(20, lambda: "new text" in indexed())


def test_a_failing_first_start_is_reported(site):
    with pytest.raises(Exception, match="connection"):
        run_worker(
            dataclasses.replace(site, database_url="postgresql://kb:kb@127.0.0.1:1/kb"),
            threading.Event(),
        )


def test_stop_ends_the_worker_promptly_and_frees_the_lock(conn, site, indexed):
    with worker(site, scan_interval=60):
        until(20, lambda: len(indexed()) == 2)
        before = time.monotonic()
    assert time.monotonic() - before < 2
    assert lock_holder(conn) is None
    assert not [t for t in threading.enumerate() if t.name.startswith("kb-")]


def test_logs_hold_ids_codes_and_counts_only(site, root, indexed, caplog):
    caplog.set_level(logging.INFO)
    (root / "zebra-name.md").write_text("# zebra-title\n\nzebra-text")
    (root / "zebra-empty.md").write_text("")
    with worker(site):
        until(20, lambda: len(indexed()) == 3)
    doc = document_id("docs", str(root / "zebra-name.md"))
    empty = document_id("docs", str(root / "zebra-empty.md"))
    assert "scan connection=docs status=ok added=4 changed=0 removed=0" in caplog.messages
    assert f"ingest document={doc} state=indexed reason=None" in caplog.messages
    assert f"ingest document={empty} state=skipped reason=empty" in caplog.messages
    assert f"project document={doc}" in caplog.messages
    assert "zebra" not in caplog.text and str(root) not in caplog.text


def test_the_proxy_really_cuts_connections(site):
    proxy = Proxy(port_of(site.database_url))
    with connect(through(site, proxy, "database_url")) as conn:
        conn.execute("select 1")
        proxy.stop()
        with pytest.raises(Exception, match="closed|terminat"):
            conn.execute("select 1")
