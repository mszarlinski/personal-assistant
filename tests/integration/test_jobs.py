from concurrent.futures import ThreadPoolExecutor, wait

import pytest
from integration.sync_helpers import execute, jobs, query

from kb.apply import purge_documents
from kb.db import connect, document_id
from kb.jobs import claim, enqueue, finish, requeue_running, retry


@pytest.fixture
def add(conn):
    def add(name, state="indexed"):
        doc = document_id("docs", name)
        execute(
            conn,
            "insert into documents (id, connection, source_id, state) values (%s, 'docs', %s, %s)",
            doc,
            name,
            state,
        )
        return doc

    return add


def queue(conn, kind, doc):
    enqueue(conn, kind, doc)
    conn.commit()


def make_due(conn):
    execute(conn, "update jobs set run_after = now() - interval '1 minute'")


def row(conn, job):
    rows = query(
        conn,
        "select *, extract(epoch from run_after - now())::float as delay from jobs where id = %s",
        job.id,
    )
    return rows[0] if rows else None


def document(conn, doc):
    return query(conn, "select * from documents where id = %s", doc)[0]


def fail_repeatedly(conn, kind, times):
    """Claim and retry the only job; return the delay after each failure."""
    delays = []
    for _ in range(times):
        make_due(conn)
        job = claim(conn, kind)
        retry(conn, job, "source_unavailable")
        delays.append(row(conn, job)["delay"])
    return delays


def test_claim_takes_ingest_jobs_by_id_and_only_of_that_kind(conn, add):
    docs = [add("c"), add("a", "purged"), add("b")]
    queue(conn, "project", docs[0])
    for doc in docs:
        queue(conn, "ingest", doc)
    assert [claim(conn, "ingest").document_id for _ in docs] == docs
    assert claim(conn, "ingest") is None
    assert jobs(conn, "project") == [docs[0]]


def test_claim_takes_projections_of_purged_documents_first(conn, add):
    docs = [add("a"), add("b", "purged"), add("c"), add("d", "purged")]
    for doc in docs:
        queue(conn, "project", doc)
    order = [claim(conn, "project").document_id for _ in docs]
    assert order == [docs[1], docs[3], docs[0], docs[2]]


def test_claim_waits_for_run_after(conn, add):
    queue(conn, "ingest", add("a"))
    execute(conn, "update jobs set run_after = now() + interval '1 minute'")
    assert claim(conn, "ingest") is None
    make_due(conn)
    assert claim(conn, "ingest") is not None


def test_new_job_is_due_even_if_the_clock_steps_back(conn, add):
    queue(conn, "ingest", add("a"))
    due = query(conn, "select run_after < now() - interval '1 day' as due from jobs")
    assert due == [{"due": True}]


def test_claim_is_committed_and_skips_locked_jobs(settings, conn, add):
    docs = [add("a"), add("b")]
    for doc in docs:
        queue(conn, "ingest", doc)
    with connect(settings) as other:
        other.execute("select 1 from jobs where document_id = %s for update", (docs[0],))
        assert claim(conn, "ingest").document_id == docs[1]
        other.rollback()
        assert jobs(other, "ingest", "running") == [docs[1]]


def test_finish_removes_only_that_job(conn, add):
    doc = add("a")
    queue(conn, "ingest", doc)
    job = claim(conn, "ingest")
    queue(conn, "ingest", doc)
    finish(conn, job)
    assert row(conn, job) is None and jobs(conn, "ingest") == [doc]


def test_retry_schedule(conn, add):
    doc = add("a", "pending")
    queue(conn, "ingest", doc)
    delays = fail_repeatedly(conn, "ingest", 4)
    assert delays == pytest.approx([5, 30, 120, 600], abs=2)
    assert document(conn, doc)["state"] == "pending"
    assert query(conn, "select state, attempts, error from jobs") == [
        {"state": "queued", "attempts": 4, "error": "source_unavailable"}
    ]

    make_due(conn)
    job = claim(conn, "ingest")
    retry(conn, job, "item_unreadable")
    failed = row(conn, job)
    assert (failed["state"], failed["attempts"]) == ("failed", 5)
    assert failed["error"] == "item_unreadable"
    after = document(conn, doc)
    assert (after["state"], after["reason"], after["version"]) == ("failed", "item_unreadable", 2)
    assert jobs(conn, "project") == [doc]
    make_due(conn)
    assert claim(conn, "ingest") is None


def test_projection_never_gives_up(conn, add):
    queue(conn, "project", add("a"))
    delays = fail_repeatedly(conn, "project", 20)
    assert delays == pytest.approx([5, 30] + [60] * 18, abs=2) and max(delays) <= 60
    assert query(conn, "select state, attempts from jobs") == [{"state": "queued", "attempts": 20}]


@pytest.mark.parametrize("kind", ["ingest", "project"])
def test_retry_gives_way_to_a_newer_job(conn, add, kind):
    doc = add("a")
    queue(conn, kind, doc)
    job = claim(conn, kind)
    queue(conn, kind, doc)
    retry(conn, job, "source_unavailable")
    assert query(conn, "select document_id, state, attempts from jobs") == [
        {"document_id": doc, "state": "queued", "attempts": 0}
    ]


def test_last_failure_gives_way_to_a_newer_job(conn, add):
    doc = add("a", "pending")
    queue(conn, "ingest", doc)
    fail_repeatedly(conn, "ingest", 4)
    make_due(conn)
    job = claim(conn, "ingest")
    queue(conn, "ingest", doc)
    retry(conn, job, "source_unavailable")
    assert row(conn, job) is None and jobs(conn, "ingest") == [doc]
    assert document(conn, doc)["state"] == "pending"


def test_last_failure_of_a_purged_document_leaves_no_failed_job(conn, add):
    doc = add("a", "pending")
    queue(conn, "ingest", doc)
    fail_repeatedly(conn, "ingest", 4)
    make_due(conn)
    job = claim(conn, "ingest")
    purge_documents(conn, [doc])
    conn.commit()
    retry(conn, job, "source_unavailable")
    assert row(conn, job) is None and document(conn, doc)["state"] == "purged"


def test_purging_removes_a_failed_ingest_job(conn, add):
    doc = add("a", "pending")
    queue(conn, "ingest", doc)
    fail_repeatedly(conn, "ingest", 5)
    assert jobs(conn, "ingest", "failed") == [doc]
    purge_documents(conn, [doc])
    assert jobs(conn, "ingest", "failed") == []


@pytest.mark.parametrize(("kind", "failures"), [("project", 0), ("ingest", 0), ("ingest", 4)])
def test_retry_does_not_deadlock_with_a_writer_queueing_the_same_job(
    conn, settings, add, kind, failures
):
    """Apply and scan lock the document and then queue its job, as this writer does."""
    doc = add("a", "pending")
    queue(conn, kind, doc)
    fail_repeatedly(conn, kind, failures)
    make_due(conn)
    with connect(settings) as worker, ThreadPoolExecutor(1) as pool:
        job = claim(worker, kind)
        conn.execute("select 1 from documents where id = %s for update", (doc,))
        retrying = pool.submit(retry, worker, job, "source_unavailable")
        wait([retrying], timeout=0.5)  # long enough to finish, or to block on the document
        try:
            enqueue(conn, kind, doc)
        finally:
            conn.commit()
            retrying.result(timeout=10)
    assert query(conn, "select document_id, state from jobs") == [
        {"document_id": doc, "state": "queued"}
    ]
    assert document(conn, doc)["state"] == "pending"


def test_requeue_running(conn, settings, add):
    docs = [add("a"), add("b")]
    for doc in docs:
        queue(conn, "ingest", doc)
    with connect(settings) as dead:
        claim(dead, "ingest")
    assert jobs(conn, "ingest", "running") == [docs[0]]
    assert requeue_running(conn) == 1
    assert jobs(conn, "ingest", "running") == [] and jobs(conn, "ingest") == docs
    assert requeue_running(conn) == 0


def test_requeue_running_gives_way_to_newer_jobs(conn, add):
    doc = add("a")
    for _ in range(2):  # two left running for the same document, and one queued
        queue(conn, "ingest", doc)
        claim(conn, "ingest")
    queue(conn, "ingest", doc)
    requeue_running(conn)
    assert query(conn, "select document_id, state from jobs") == [
        {"document_id": doc, "state": "queued"}
    ]


def test_requeue_running_keeps_one_of_two_running_jobs(conn, add):
    doc = add("a")
    for _ in range(2):
        queue(conn, "ingest", doc)
        claim(conn, "ingest")
    requeue_running(conn)
    assert jobs(conn, "ingest") == [doc] and jobs(conn, "ingest", "running") == []


def test_requeue_running_can_be_limited_to_one_kind(conn, add):
    doc = add("a")
    for kind in ("ingest", "project"):
        queue(conn, kind, doc)
        claim(conn, kind)
    assert requeue_running(conn, "project") == 1
    assert jobs(conn, "project") == [doc] and jobs(conn, "ingest", "running") == [doc]
    assert requeue_running(conn) == 1
    assert jobs(conn, "ingest") == [doc]


def test_requeue_running_commits_each_job(conn, settings, add):
    """Holding several queued jobs at once could deadlock with an apply queueing the same ones."""
    docs = [add("a"), add("b")]
    for doc in docs:
        queue(conn, "project", doc)
        claim(conn, "project")
    with connect(settings) as writer, ThreadPoolExecutor(1) as pool:
        enqueue(writer, "project", docs[1])
        requeueing = pool.submit(requeue_running, conn)
        wait([requeueing], timeout=0.5)  # blocks on the second job until the writer commits
        try:
            enqueue(writer, "project", docs[0])
        finally:
            writer.commit()
            requeueing.result(timeout=10)
    assert sorted(jobs(conn, "project")) == sorted(docs)
    assert jobs(conn, "project", "running") == []
