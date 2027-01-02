import logging

import openpyxl
import psycopg
import pytest
from integration.sync_helpers import (
    after,
    clear_jobs,
    company,
    configure,
    execute,
    failing,
    get,
    ingest_all,
    jobs,
    query,
    rules,
    texts,
)
from psycopg.pq import TransactionStatus
from psycopg.types.json import Jsonb

from kb.access.apply import apply_company, apply_private
from kb.connectors.base import ItemGone, ItemPrivate, ItemUnreadable, RetryLater
from kb.ingest import reader
from kb.ingest.reader import ingest
from kb.ingest.scan import scan
from kb.storage.db import connect
from kb.storage.jobs import claim


@pytest.fixture
def path(conn, tmp_path):
    """One file, scanned but not yet ingested."""
    root = tmp_path.resolve() / "docs"
    root.mkdir()
    (root / "a.md").write_text("# A\n\nalpha")
    configure(conn, root)
    scan(conn, "docs")
    return root / "a.md"


@pytest.fixture
def indexed(conn, path):
    """The same file indexed, then changed and scanned again."""
    ingest_all(conn)
    clear_jobs(conn)
    path.write_text("# New\n\nnew text")
    scan(conn, "docs")
    return path


def fail_five_times(conn):
    for _ in range(5):
        execute(conn, "update jobs set run_after = now() - interval '1 minute'")
        ingest(conn, claim(conn, "ingest"))


def last_job(conn):
    return query(conn, "select * from jobs where kind = 'ingest' order by id desc limit 1")[0]


@pytest.mark.parametrize("purge", [True, False])
def test_marked_private_during_ingest(conn, settings, path, monkeypatch, purge):
    """Both with a normal apply and if only the stored rules had changed."""

    def mark():
        assert conn.info.transaction_status == TransactionStatus.IDLE
        with connect(settings) as owner:
            if purge:
                apply_private(owner, rules(str(path)))
            else:
                body = Jsonb(rules(str(path)).to_json())
                owner.execute("update config set body = %s where kind = 'private'", (body,))

    after(monkeypatch, "fetch", mark)
    ingest_all(conn)
    row = get(conn, path)
    assert row["state"] == "purged" and row["source_id"] is None and row["title"] is None
    assert query(conn, "select * from chunks") == []
    assert jobs(conn, "ingest") == [] and jobs(conn, "ingest", "running") == []
    assert jobs(conn, "project") == [row["id"]]


def test_apply_waits_for_a_store_in_progress_and_then_purges_it(conn, settings, path, monkeypatch):
    """The rules can't change between the last check and the commit of the text."""
    real = psycopg.Cursor.executemany
    blocked = []

    def executemany(self, *args, **kwargs):
        with connect(settings) as owner:
            owner.execute("set lock_timeout = '200ms'")
            with pytest.raises(psycopg.errors.LockNotAvailable):
                apply_private(owner, rules(str(path)))
            owner.rollback()
        blocked.append(True)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(psycopg.Cursor, "executemany", executemany)
    ingest_all(conn)
    assert blocked and get(conn, path)["state"] == "indexed"
    apply_private(conn, rules(str(path)))
    assert get(conn, path)["state"] == "purged" and texts(conn, path) == []


def test_private_item_is_purged(conn, indexed, monkeypatch):
    failing(monkeypatch, "fetch", ItemPrivate())
    ingest_all(conn)
    assert get(conn, indexed)["state"] == "purged" and texts(conn, indexed) == []
    assert jobs(conn, "ingest", "running") == []


def test_file_deleted_before_ingest(conn, path):
    path.unlink()
    ingest_all(conn)
    assert get(conn, path)["state"] == "pending"
    assert jobs(conn, "ingest") == [] and jobs(conn, "ingest", "running") == []
    assert scan(conn, "docs").removed == 1
    assert get(conn, path)["state"] == "purged"


def test_file_that_was_only_briefly_gone_is_ingested_after_the_next_scan(conn, path, monkeypatch):
    """Its fingerprint is unchanged, so the scan alone could not tell that it was never read."""
    with monkeypatch.context() as patch:
        failing(patch, "fetch", ItemGone())
        ingest_all(conn)
    scan(conn, "docs")
    ingest_all(conn)
    assert get(conn, path)["state"] == "indexed"


def test_bad_file_does_not_block_others(conn, path):
    bad = path.with_name("0.txt")
    bad.write_bytes(b"\xff\xfe")
    scan(conn, "docs")
    ingest_all(conn)
    row = get(conn, bad)
    assert (row["state"], row["reason"], row["title"]) == ("skipped", "not_text", None)
    assert get(conn, path)["state"] == "indexed"


def test_skip_removes_the_old_text(conn, indexed):
    indexed.write_bytes(b"\xff")
    ingest_all(conn)
    row = get(conn, indexed)
    assert (row["state"], row["reason"], row["title"]) == ("skipped", "not_text", None)
    assert row["version"] == 3 and texts(conn, indexed) == []
    assert jobs(conn, "project") == [row["id"]] and jobs(conn, "ingest", "running") == []


def test_repaired_file_is_indexed_and_its_reason_cleared(conn, indexed):
    indexed.write_bytes(b"\xff")
    ingest_all(conn)
    indexed.write_text("fine again")
    scan(conn, "docs")
    ingest_all(conn)
    row = get(conn, indexed)
    assert (row["state"], row["reason"]) == ("indexed", None)
    assert texts(conn, indexed) == ["fine again"]


def test_shorter_text_leaves_no_old_chunks(conn, path):
    path.write_text("\n\n".join("x" * 1000 for _ in range(3)))
    ingest_all(conn)
    assert len(texts(conn, path)) == 3
    path.write_text("short")
    scan(conn, "docs")
    ingest_all(conn)
    assert texts(conn, path) == ["short"]


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (ItemUnreadable(), "item_unreadable"),
        (RetryLater(), "source_unavailable"),
        (ValueError("secret/path"), "internal_error"),
    ],
)
def test_failures_are_retried_with_a_fixed_reason(conn, path, monkeypatch, caplog, error, reason):
    failing(monkeypatch, "fetch", error)
    with caplog.at_level(logging.DEBUG):
        ingest(conn, claim(conn, "ingest"))
    job = last_job(conn)
    assert (job["state"], job["attempts"], job["error"]) == ("queued", 1, reason)
    assert get(conn, path)["state"] == "pending"
    assert "secret" not in caplog.text and str(path) not in caplog.text
    if reason == "internal_error":
        assert "ValueError" in caplog.text and str(job["document_id"]) in caplog.text


def test_failure_while_storing_rolls_back_and_is_retried(conn, indexed, monkeypatch):
    def boom(*args):
        raise RuntimeError("boom")

    monkeypatch.setattr("kb.ingest.reader.enqueue", boom)
    ingest_all(conn)
    assert last_job(conn)["error"] == "internal_error"
    assert texts(conn, indexed) == ["# A\n\nalpha"] and get(conn, indexed)["version"] == 2


def test_lost_database_connection_is_raised_not_hidden(conn, path, monkeypatch):
    job = claim(conn, "ingest")
    after(monkeypatch, "fetch", conn.close)
    with pytest.raises(psycopg.OperationalError):
        ingest(conn, job)


def test_failed_new_file_is_marked_failed(conn, path, monkeypatch):
    failing(monkeypatch, "fetch", ItemUnreadable())
    fail_five_times(conn)
    row = get(conn, path)
    assert (row["state"], row["reason"]) == ("failed", "item_unreadable")
    assert last_job(conn)["state"] == "failed"


def test_failed_update_keeps_the_old_version_searchable(conn, indexed, monkeypatch):
    before = get(conn, indexed)
    failing(monkeypatch, "fetch", ItemUnreadable())
    fail_five_times(conn)
    assert get(conn, indexed) == before and before["state"] == "indexed"
    assert texts(conn, indexed) == ["# A\n\nalpha"]
    assert last_job(conn)["state"] == "failed" and jobs(conn, "project") == []


def test_version_changed_during_ingest_discards_the_work(conn, settings, path, monkeypatch):
    def change_access():
        with connect(settings) as owner:
            apply_company(owner, company(path.parent, {".": ["finance"]}))

    after(monkeypatch, "fetch", change_access)
    ingest(conn, claim(conn, "ingest"))
    row = get(conn, path)
    assert row["state"] == "pending" and texts(conn, path) == []
    assert jobs(conn, "ingest") == [row["id"]] and jobs(conn, "ingest", "running") == []
    ingest_all(conn)
    row = get(conn, path)
    assert row["state"] == "indexed" and row["access"] == ["group:finance"]


def test_purged_and_restored_during_ingest(conn, settings, path, monkeypatch):
    """The old read is discarded, and the job queued by the restoring scan does the work."""

    def replace():
        path.unlink()
        with connect(settings) as other:
            scan(other, "docs")
            path.write_text("second life")
            scan(other, "docs")

    after(monkeypatch, "fetch", replace)
    ingest(conn, claim(conn, "ingest"))
    assert texts(conn, path) == [] and get(conn, path)["state"] == "pending"
    ingest_all(conn)
    assert texts(conn, path) == ["second life"]


def test_file_changed_and_scanned_during_ingest_ends_with_the_new_text(
    conn, settings, path, monkeypatch
):
    def edit():
        path.write_text("newer text")
        with connect(settings) as other:
            assert scan(other, "docs").changed == 1

    after(monkeypatch, "fetch", edit)
    ingest_all(conn)
    assert texts(conn, path) == ["newer text"] and jobs(conn, "ingest") == []


def test_purged_document_is_not_read(conn, path, monkeypatch):
    job = claim(conn, "ingest")
    apply_private(conn, rules(str(path)))
    failing(monkeypatch, "fetch", AssertionError("read"))
    ingest(conn, job)
    assert get(conn, path)["state"] == "purged" and jobs(conn, "ingest") == []


@pytest.mark.parametrize(
    ("missing", "when"),
    [("private", "before"), ("private", "during"), ("company", "before"), ("connection", "before")],
)
def test_missing_config_stores_nothing_until_the_next_scan(conn, path, monkeypatch, missing, when):
    def remove():
        if missing == "connection":
            body = Jsonb(company(path.parent, name="other").to_json())
            execute(conn, "update config set body = %s where kind = 'company'", body)
        else:
            execute(conn, "delete from config where kind = %s", missing)

    with monkeypatch.context() as patch:
        if when == "before":
            remove()
            failing(patch, "fetch", AssertionError("read"))
        else:
            after(patch, "fetch", remove)
        ingest_all(conn)
    assert get(conn, path)["state"] == "pending" and texts(conn, path) == []
    assert query(conn, "select * from jobs") == []

    configure(conn, path.parent)
    scan(conn, "docs")
    ingest_all(conn)
    assert get(conn, path)["state"] == "indexed"


def test_connection_removed_during_ingest(conn, settings, path, monkeypatch):
    def remove():
        with connect(settings) as owner:
            apply_company(owner, company(path.parent, name="other"))

    after(monkeypatch, "fetch", remove)
    ingest_all(conn)
    assert get(conn, path)["state"] == "purged" and texts(conn, path) == []
    assert jobs(conn, "ingest") == [] and jobs(conn, "ingest", "running") == []


def test_unsupported_file_is_never_fetched(conn, path, monkeypatch):
    other = path.with_name("drawing.dwg")
    other.write_bytes(b"lines")
    path.unlink()
    scan(conn, "docs")
    failing(monkeypatch, "fetch", AssertionError("read"))
    ingest_all(conn)
    row = get(conn, other)
    assert (row["state"], row["reason"]) == ("skipped", "unsupported_type")
    assert jobs(conn, "ingest") == []


def test_unsupported_file_marked_private_during_ingest_is_purged(conn, settings, path, monkeypatch):
    """It isn't fetched, so only the last check can notice."""
    other = path.with_name("drawing.dwg")
    other.write_bytes(b"lines")
    path.unlink()
    scan(conn, "docs")
    real = reader.supported_type

    def mark(filename):
        with connect(settings) as owner:
            body = Jsonb(rules(str(other)).to_json())
            owner.execute("update config set body = %s where kind = 'private'", (body,))
        return real(filename)

    monkeypatch.setattr(reader, "supported_type", mark)
    ingest_all(conn)
    assert get(conn, other)["state"] == "purged"


def test_table_rows_are_stored_whole(conn, path):
    book = openpyxl.Workbook()
    rows = [f"Item {i} | some words about it" for i in range(100)]
    for row in rows:
        book.active.append(row.split(" | "))
    sheet = path.with_name("list.xlsx")
    book.save(sheet)
    scan(conn, "docs")
    ingest_all(conn)
    stored = texts(conn, sheet)
    assert len(stored) > 1
    assert [line for text in stored for line in text.split("\n")] == ["Sheet: Sheet", *rows]
