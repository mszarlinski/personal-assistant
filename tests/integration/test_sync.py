import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import pytest
from integration.sync_helpers import (
    after,
    clear_jobs,
    company,
    configure,
    connection_row,
    execute,
    fail_for_good,
    failing,
    get,
    ingest_all,
    jobs,
    query,
    rules,
    texts,
)
from psycopg.pq import TransactionStatus

from kb.access.apply import apply_company, apply_private
from kb.connectors.base import Item, Listing
from kb.connectors.filesystem import FilesystemConnector
from kb.ingest.scan import ScanResult, UnknownConnection, _store, scan
from kb.storage.db import connect, document_id
from kb.storage.jobs import claim, enqueue, retry


@pytest.fixture
def root(tmp_path):
    folder = tmp_path.resolve() / "docs"
    (folder / "sub").mkdir(parents=True)
    (folder / "a.md").write_text("# A\n\nalpha")
    (folder / "sub" / "b.md").write_text("# B\n\nbeta")
    return folder


@pytest.fixture
def synced(conn, root):
    """Both files indexed, with no jobs left."""
    configure(conn, root)
    scan(conn, "docs")
    ingest_all(conn)
    clear_jobs(conn)
    return root


def test_nothing_is_indexed_before_private_rules_are_applied(conn, root):
    apply_company(conn, company(root))
    assert scan(conn, "docs") == ScanResult("error", 0, 0, 0)
    row = connection_row(conn)
    assert (row["status"], row["detail"]) == ("error", "private_rules_not_applied")
    assert row["last_success_at"] is None
    assert query(conn, "select * from documents") == []


def test_unknown_connection_is_a_clear_error(conn, root):
    with pytest.raises(UnknownConnection, match="docs"):
        scan(conn, "docs")
    configure(conn, root)
    with pytest.raises(UnknownConnection, match="other"):
        scan(conn, "other")
    assert query(conn, "select * from connections") == []


def test_new_file_is_pending_then_indexed(conn, root):
    configure(conn, root)
    assert scan(conn, "docs") == ScanResult("ok", 2, 0, 0)
    path = root / "a.md"
    doc = document_id("docs", str(path))
    row = get(conn, path)
    assert (row["state"], row["version"]) == ("pending", 1)
    assert row["source_id"] == str(path) and row["link"] == path.as_uri()
    assert row["access"] == ["group:everyone"] and row["seen_fingerprint"]
    assert sorted(jobs(conn, "ingest")) == sorted([doc, document_id("docs", f"{root}/sub/b.md")])

    ingest_all(conn)
    row = get(conn, path)
    assert (row["state"], row["title"], row["version"]) == ("indexed", "A", 2)
    assert texts(conn, path) == ["# A\n\nalpha"]
    assert doc in jobs(conn, "project") and jobs(conn, "ingest") == []


def test_successful_scan_is_recorded(conn, synced):
    row = connection_row(conn)
    assert (row["status"], row["detail"]) == ("ok", None) and row["last_success_at"]


def test_unchanged_file_queues_nothing(conn, synced):
    before = query(conn, "select * from documents order by id")
    assert scan(conn, "docs") == ScanResult("ok", 0, 0, 0)
    assert query(conn, "select * from documents order by id") == before
    assert query(conn, "select * from jobs") == []


def test_changed_file_stays_searchable_until_reingested(conn, synced):
    path = synced / "a.md"
    path.write_text("# A2\n\nnew text")
    assert scan(conn, "docs") == ScanResult("ok", 0, 1, 0)
    assert get(conn, path)["state"] == "indexed" and texts(conn, path) == ["# A\n\nalpha"]
    assert jobs(conn, "ingest") == [document_id("docs", str(path))]
    ingest_all(conn)
    assert get(conn, path)["title"] == "A2" and texts(conn, path) == ["# A2\n\nnew text"]


def test_new_parser_version_reads_every_file_once(conn, synced, monkeypatch):
    path = synced / "a.md"
    apply_private(conn, rules(str(synced / "sub" / "b.md")))
    conn.commit()
    clear_jobs(conn)
    monkeypatch.setattr("kb.ingest.scan.PARSER_VERSION", 999)
    assert scan(conn, "docs") == ScanResult("ok", 0, 1, 0)
    assert jobs(conn, "ingest") == [document_id("docs", str(path))]
    assert get(conn, path)["state"] == "indexed" and texts(conn, path) == ["# A\n\nalpha"]
    ingest_all(conn)
    assert scan(conn, "docs") == ScanResult("ok", 0, 0, 0)
    assert jobs(conn, "ingest") == []


def test_changed_access_is_projected_without_reading_the_file(conn, synced):
    path = synced / "a.md"
    execute(conn, "update documents set access = '{group:old}' where source_id = %s", str(path))
    assert scan(conn, "docs") == ScanResult("ok", 0, 1, 0)
    row = get(conn, path)
    assert row["access"] == ["group:everyone"] and row["version"] == 3
    assert jobs(conn, "project") == [row["id"]] and jobs(conn, "ingest") == []


def test_deleted_file_is_purged(conn, synced):
    path = synced / "a.md"
    path.unlink()
    assert scan(conn, "docs") == ScanResult("ok", 0, 0, 1)
    row = get(conn, path)
    assert row["state"] == "purged" and row["source_id"] is None
    assert texts(conn, path) == [] and jobs(conn, "project") == [row["id"]]
    assert scan(conn, "docs") == ScanResult("ok", 0, 0, 0)


def test_deleted_then_restored_file_returns(conn, synced):
    path = synced / "a.md"
    original = get(conn, path)
    path.unlink()
    scan(conn, "docs")
    path.write_text("# Back\n\nagain")
    assert scan(conn, "docs") == ScanResult("ok", 1, 0, 0)
    row = get(conn, path)
    assert row["state"] == "pending" and row["source_id"] == str(path)
    assert row["link"] == original["link"] and row["access"] == original["access"]
    assert row["modified_at"] and row["seen_fingerprint"]
    ingest_all(conn)
    row = get(conn, path)
    assert (row["id"], row["state"], row["title"]) == (original["id"], "indexed", "Back")
    assert row["version"] > original["version"]
    assert texts(conn, path) == ["# Back\n\nagain"]


def test_unmarked_file_returns(conn, synced):
    apply_private(conn, rules(str(synced / "a.md")))
    assert get(conn, synced / "a.md")["state"] == "purged"
    assert scan(conn, "docs") == ScanResult("ok", 0, 0, 0)
    apply_private(conn, rules())
    assert scan(conn, "docs").added == 1


def test_unreadable_subfolder_keeps_its_documents(conn, synced):
    (synced / "a.md").unlink()
    execute(conn, "update connections set last_success_at = 'epoch'")
    (synced / "sub").chmod(0)
    try:
        assert scan(conn, "docs") == ScanResult("warning", 0, 0, 1)
    finally:
        (synced / "sub").chmod(0o700)
    assert get(conn, synced / "sub" / "b.md")["state"] == "indexed"
    assert texts(conn, synced / "sub" / "b.md")
    row = connection_row(conn)
    assert (row["status"], row["detail"]) == ("warning", "unreadable_items")
    assert row["last_success_at"].year > 1970


def test_unreadable_folder_does_not_protect_its_namesakes(conn, root):
    (root / "sub-other.md").write_text("other")
    configure(conn, root)
    scan(conn, "docs")
    (root / "sub-other.md").unlink()
    (root / "sub").chmod(0)
    try:
        assert scan(conn, "docs").removed == 1
    finally:
        (root / "sub").chmod(0o700)


def test_missing_root_keeps_everything(conn, synced):
    before = query(conn, "select * from documents order by id")
    success = connection_row(conn)["last_success_at"]
    synced.rename(synced.with_name("unmounted"))
    assert scan(conn, "docs") == ScanResult("error", 0, 0, 0)
    assert query(conn, "select * from documents order by id") == before
    row = connection_row(conn)
    assert (row["status"], row["detail"]) == ("error", "source_unavailable")
    assert row["last_success_at"] == success


def test_unexpected_listing_error_is_recorded_without_its_message(
    conn, synced, monkeypatch, caplog
):
    failing(monkeypatch, "list_items", ValueError("secret/path"))
    with caplog.at_level(logging.DEBUG):
        assert scan(conn, "docs").status == "error"
    assert connection_row(conn)["detail"] == "internal_error"
    assert "ValueError" in caplog.text and "secret" not in caplog.text


@pytest.mark.parametrize("kind", ["private", "company"])
def test_rules_changed_during_scan(conn, settings, synced, monkeypatch, kind):
    (synced / "new.md").write_text("new")
    (synced / "a.md").unlink()
    before = query(conn, "select * from documents order by id")
    status = connection_row(conn)

    def apply():
        assert conn.info.transaction_status == TransactionStatus.IDLE
        with connect(settings) as owner:
            if kind == "private":
                apply_private(owner, rules(str(synced / "new.md")))
            else:
                apply_company(owner, company(synced))

    after(monkeypatch, "list_items", apply)
    assert scan(conn, "docs") == ScanResult("superseded", 0, 0, 0)
    assert query(conn, "select * from documents order by id") == before
    assert connection_row(conn) == status and query(conn, "select * from jobs") == []


def test_superseded_failure_does_not_touch_the_connection(conn, synced, monkeypatch):
    status = connection_row(conn)

    def apply_and_disappear():
        apply_private(conn, rules())
        raise OSError

    after(monkeypatch, "list_items", apply_and_disappear)
    assert scan(conn, "docs").status == "superseded"
    assert connection_row(conn) == status


def test_failed_store_leaves_no_trace(conn, synced, monkeypatch):
    """The fingerprint and the job are stored together, so a crash between them loses nothing."""
    path = synced / "a.md"
    path.write_text("# A2\n\nchanged")
    before = get(conn, path)

    def boom(*args):
        raise RuntimeError("boom")

    with monkeypatch.context() as patch:
        patch.setattr("kb.ingest.scan.enqueue", boom)
        with pytest.raises(RuntimeError):
            scan(conn, "docs")
    assert get(conn, path) == before
    assert scan(conn, "docs").changed == 1


def test_changed_file_replaces_its_failed_job(conn, synced):
    path = synced / "a.md"
    doc = document_id("docs", str(path))
    enqueue(conn, "ingest", doc)
    execute(conn, "update jobs set state = 'failed'")
    scan(conn, "docs")
    assert jobs(conn, "ingest", "failed") == [doc]
    os.utime(path)
    scan(conn, "docs")
    assert jobs(conn, "ingest", "failed") == [] and jobs(conn, "ingest") == [doc]


def test_changed_file_is_read_at_once_despite_an_earlier_retry(conn, synced):
    path = synced / "a.md"
    enqueue(conn, "ingest", document_id("docs", str(path)))
    for _ in range(4):
        execute(conn, "update jobs set run_after = now() - interval '1 minute'")
        retry(conn, claim(conn, "ingest"), "item_unreadable")
    path.write_text("edited")
    scan(conn, "docs")
    assert query(conn, "select attempts, error from jobs") == [{"attempts": 0, "error": None}]
    ingest_all(conn)
    assert texts(conn, path) == ["edited"]


def test_files_that_failed_while_the_root_was_away_are_read_when_it_returns(conn, root):
    configure(conn, root)
    scan(conn, "docs")
    away = root.with_name("unmounted")
    root.rename(away)
    scan(conn, "docs")
    fail_for_good(conn)
    assert get(conn, root / "a.md")["state"] == "failed"
    away.rename(root)
    assert scan(conn, "docs") == ScanResult("ok", 0, 0, 0)
    ingest_all(conn)
    for path in (root / "a.md", root / "sub" / "b.md"):
        assert (get(conn, path)["state"], get(conn, path)["reason"]) == ("indexed", None)
    assert jobs(conn, "ingest", "failed") == []


def test_files_that_failed_in_an_unreadable_folder_are_read_when_it_is_readable(conn, root):
    configure(conn, root)
    scan(conn, "docs")
    (root / "sub").chmod(0)
    try:
        assert scan(conn, "docs").status == "warning"
        fail_for_good(conn)
    finally:
        (root / "sub").chmod(0o700)
    path = root / "sub" / "b.md"
    assert get(conn, path)["state"] == "failed"
    assert scan(conn, "docs").status == "ok"
    ingest_all(conn)
    assert get(conn, path)["state"] == "indexed" and jobs(conn, "ingest", "failed") == []


def test_broken_file_stays_failed_while_the_connection_is_healthy(conn, root):
    path = root / "a.md"
    path.chmod(0)
    try:
        configure(conn, root)
        scan(conn, "docs")
        fail_for_good(conn)
        failed = get(conn, path)
        for _ in range(3):
            assert scan(conn, "docs") == ScanResult("ok", 0, 0, 0)
    finally:
        path.chmod(0o600)
    assert failed["state"] == "failed" and get(conn, path) == failed
    assert jobs(conn, "ingest", "failed") == [failed["id"]] and jobs(conn, "ingest") == []


def test_applying_private_rules_does_not_wait_long_for_a_large_import(
    conn, settings, root, monkeypatch
):
    """Apply waits for the store to commit, and a file stays searchable until then."""
    configure(conn, root)
    now = datetime.now(UTC)
    paths = [f"{root}/{i}.md" for i in range(5000)]
    items = [Item(p, p, f"file://{p}", now, "1", ["group:everyone"]) for p in paths]
    monkeypatch.setattr(FilesystemConnector, "list_items", lambda self: Listing(items, [], 0))
    storing = threading.Event()

    def store(*args):
        storing.set()
        return _store(*args)

    monkeypatch.setattr("kb.ingest.scan._store", store)
    with connect(settings) as worker, ThreadPoolExecutor(1) as pool:
        scanning = pool.submit(scan, worker, "docs")
        assert storing.wait(10)
        start = time.monotonic()
        apply_private(conn, rules(paths[0]))
        elapsed = time.monotonic() - start
        assert scanning.result() == ScanResult("ok", 5000, 0, 0)
    assert get(conn, paths[0])["state"] == "purged"
    assert len(jobs(conn, "ingest")) == 4999
    assert elapsed < 6  # about 12 seconds when rows are written one at a time
