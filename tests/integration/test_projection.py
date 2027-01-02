import threading
import traceback
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest
from opensearchpy.exceptions import ConnectionError as OpenSearchConnectionError
from opensearchpy.exceptions import RequestError
from psycopg.pq import TransactionStatus

import kb.search.index
from kb.access.apply import purge_documents
from kb.search.index import (
    IndexRefused,
    ProjectionError,
    create_index,
    index_contents,
    index_is_current,
    project,
    rebuild,
)
from kb.storage.db import connect, document_id
from kb.storage.jobs import Job, enqueue


@pytest.fixture
def index(os_client, settings):
    create_index(os_client, settings.index_name)
    return settings.index_name


def set_document(conn, path, chunks, access=("group:a",), title="Title"):
    """Store the document as ingest would: replace the chunks and raise the version."""
    doc = document_id("docs", path)
    conn.execute(
        "insert into documents (id, connection, source_id, title, state, access)"
        " values (%s, 'docs', %s, %s, 'indexed', %s) on conflict (id) do update set"
        " state = 'indexed', source_id = excluded.source_id, title = excluded.title,"
        " access = excluded.access, version = documents.version + 1",
        (doc, path, title, list(access)),
    )
    conn.execute("delete from chunks where document_id = %s", (doc,))
    with conn.cursor() as cur:
        cur.executemany(
            "insert into chunks values (%s, %s, %s)", [(doc, i, t) for i, t in enumerate(chunks)]
        )
    conn.commit()
    return doc


def job(doc):
    return Job(id=1, kind="project", document_id=doc, attempts=0)


def postgres_contents(conn):
    rows = conn.execute(
        "select document_id, ordinal, text, access from chunks"
        " join documents on id = document_id where state = 'indexed'"
    ).fetchall()
    return {
        (str(r["document_id"]), r["ordinal"], r["text"], tuple(sorted(r["access"]))) for r in rows
    }


def matches(os_client, index, word):
    os_client.indices.refresh(index=index)
    query = {"multi_match": {"query": word, "fields": ["title", "text"]}}
    return os_client.count(index=index, body={"query": query})["count"]


def run_jobs(conn, os_client, index):
    for row in conn.execute("select id, kind, document_id, attempts from jobs").fetchall():
        project(conn, os_client, index, Job(**row))


def test_index_matches_postgres(conn, os_client, index):
    docs = [
        set_document(conn, "/a.md", ["one", "two"], ["user:ana", "group:a"]),
        set_document(conn, "/b.md", ["three"], []),
    ]
    for doc in docs:
        project(conn, os_client, index, job(doc))
    assert index_contents(os_client, index) == postgres_contents(conn)
    stored = os_client.get(index=index, id=f"{docs[0]}:1")["_source"]
    assert stored == {
        "document_id": str(docs[0]),
        "ordinal": 1,
        "doc_version": 1,
        "access": ["user:ana", "group:a"],
        "title": "Title",
        "text": "two",
    }


def test_shorter_document_leaves_no_old_chunks(conn, os_client, index):
    doc = set_document(conn, "/a.md", ["1", "2", "3", "4", "5"])
    project(conn, os_client, index, job(doc))
    assert len(index_contents(os_client, index)) == 5
    set_document(conn, "/a.md", ["new 1", "new 2"])
    project(conn, os_client, index, job(doc))
    assert index_contents(os_client, index) == postgres_contents(conn)
    assert len(index_contents(os_client, index)) == 2


def test_purged_document_leaves_nothing(conn, os_client, index):
    doc = set_document(conn, "/a.md", ["the quokka file"], title="Heronbill")
    other = set_document(conn, "/b.md", ["other"])
    project(conn, os_client, index, job(doc))
    project(conn, os_client, index, job(other))
    assert matches(os_client, index, "quokka") == matches(os_client, index, "heronbill") == 1
    purge_documents(conn, [doc])
    project(conn, os_client, index, job(doc))
    assert matches(os_client, index, "quokka") == matches(os_client, index, "heronbill") == 0
    assert index_contents(os_client, index) == {(str(other), 0, "other", ("group:a",))}


def test_purged_text_is_not_searchable_when_project_returns(conn, os_client, index):
    """Searches without refreshing first, as a user would."""
    doc = set_document(conn, "/a.md", ["the quokka file"], title="Heronbill")
    query = {"query": {"multi_match": {"query": "quokka heronbill", "fields": ["title", "text"]}}}
    project(conn, os_client, index, job(doc))
    assert os_client.count(index=index, body=query)["count"] == 1
    purge_documents(conn, [doc])
    project(conn, os_client, index, job(doc))
    assert os_client.count(index=index, body=query)["count"] == 0


@pytest.mark.parametrize("state", ["pending", "skipped", "failed", "purged"])
def test_only_indexed_documents_are_in_the_index(conn, os_client, index, state):
    doc = set_document(conn, "/a.md", ["one", "two"])
    project(conn, os_client, index, job(doc))
    # The chunks stay in Postgres here, so only the state can keep them out of the index.
    conn.execute("update documents set state = %s, version = version + 1", (state,))
    project(conn, os_client, index, job(doc))
    assert index_contents(os_client, index) == set()


def test_missing_document_row_is_treated_as_purged(conn, os_client, index):
    doc = set_document(conn, "/a.md", ["one"])
    project(conn, os_client, index, job(doc))
    conn.execute("delete from documents")
    project(conn, os_client, index, job(doc))
    assert index_contents(os_client, index) == set()


def test_projecting_twice_changes_nothing(conn, os_client, index):
    doc = set_document(conn, "/a.md", ["one", "two"])
    project(conn, os_client, index, job(doc))
    before = index_contents(os_client, index)
    project(conn, os_client, index, job(doc))
    assert index_contents(os_client, index) == before == postgres_contents(conn)


def test_late_job_cannot_resurrect_a_purged_document(conn, os_client, index):
    doc = set_document(conn, "/a.md", ["one", "two"])
    old = job(doc)
    project(conn, os_client, index, old)
    purge_documents(conn, [doc])
    project(conn, os_client, index, job(doc))
    project(conn, os_client, index, old)
    assert index_contents(os_client, index) == set()


def test_restored_document_returns(conn, os_client, index):
    doc = set_document(conn, "/a.md", ["one", "two"])
    project(conn, os_client, index, job(doc))
    purge_documents(conn, [doc])
    project(conn, os_client, index, job(doc))
    set_document(conn, "/a.md", ["one", "two", "three"])
    project(conn, os_client, index, job(doc))
    assert len(index_contents(os_client, index)) == 3


def test_access_change_is_projected(conn, os_client, index):
    doc = set_document(conn, "/a.md", ["one", "two", "three"], ["group:a", "group:b"])
    project(conn, os_client, index, job(doc))
    conn.execute("update documents set access = '{user:ana}', version = version + 1")
    project(conn, os_client, index, job(doc))
    contents = index_contents(os_client, index)
    assert len(contents) == 3
    assert {access for *_, access in contents} == {("user:ana",)}


def test_accent_folding(conn, os_client, index):
    project(conn, os_client, index, job(set_document(conn, "/a.md", ["to jest zażółć tekst"])))
    assert matches(os_client, index, "zazolc") == 1
    assert matches(os_client, index, "ZAŻÓŁĆ") == 1
    assert matches(os_client, index, "inne") == 0


def test_mapping_is_strict(os_client, index):
    with pytest.raises(RequestError, match="strict_dynamic_mapping_exception"):
        os_client.index(index=index, id="x", body={"path": "/a"})


def test_rebuild_from_postgres(conn, os_client, index):
    a = set_document(conn, "/a.md", ["one", "two"])
    b = set_document(conn, "/b.md", ["three"], ["user:ana"])
    gone = set_document(conn, "/c.md", ["four"])
    purge_documents(conn, [gone])
    for doc in (a, b, gone):
        project(conn, os_client, index, job(doc))
    before = index_contents(os_client, index)
    conn.execute("delete from jobs")
    os_client.indices.delete(index=index)

    assert rebuild(conn, os_client, index) == 3
    run_jobs(conn, os_client, index)
    assert index_contents(os_client, index) == before == postgres_contents(conn)


def test_rebuild_empties_an_existing_index_and_keeps_queued_jobs(conn, os_client, index):
    doc = set_document(conn, "/a.md", ["one"])
    project(conn, os_client, index, job(doc))
    enqueue(conn, "project", doc)
    assert rebuild(conn, os_client, index) == 1
    assert index_contents(os_client, index) == set()
    conn.rollback()  # the jobs must already be committed
    assert conn.execute("select count(*) as n from jobs").fetchone()["n"] == 1


def test_a_rebuild_that_opensearch_refuses_keeps_the_old_index(conn, os_client, index, monkeypatch):
    project(conn, os_client, index, job(set_document(conn, "/a.md", ["one"])))
    before = index_contents(os_client, index)
    # What OpenSearch says when it doesn't have the dictionary.
    analysis = {"filter": {"polish": {"type": "hunspell", "locale": "xx_XX"}}}
    monkeypatch.setattr(kb.search.index, "INDEX_BODY", {"settings": {"analysis": analysis}})
    with pytest.raises(IndexRefused, match="docker compose up -d --wait"):
        rebuild(conn, os_client, index)
    assert index_contents(os_client, index) == before
    assert conn.execute("select * from jobs").fetchall() == []
    monkeypatch.undo()
    rebuild(conn, os_client, index)
    assert index_contents(os_client, index) == set()
    assert not os_client.indices.exists(index=f"{index}-trial")  # the trial one is gone


def test_a_trial_index_left_by_a_crash_does_not_stop_a_rebuild(conn, os_client, index):
    os_client.indices.create(index=f"{index}-trial")
    rebuild(conn, os_client, index)
    assert not os_client.indices.exists(index=f"{index}-trial")


def test_create_index_twice_keeps_the_contents(conn, os_client, index):
    project(conn, os_client, index, job(set_document(conn, "/a.md", ["one"])))
    create_index(os_client, index)
    assert len(index_contents(os_client, index)) == 1


def test_only_an_index_of_this_version_is_current(conn, os_client, index):
    assert index_is_current(os_client, index)
    os_client.indices.put_mapping(index=index, body={"_meta": {"version": 1}})
    assert not index_is_current(os_client, index)
    create_index(os_client, index)  # leaves an existing index alone
    assert not index_is_current(os_client, index)
    rebuild(conn, os_client, index)
    assert index_is_current(os_client, index)
    os_client.indices.delete(index=index)
    assert not index_is_current(os_client, index)


def test_create_index_from_two_starters(os_client, settings):
    barrier = threading.Barrier(2)

    def start(_):
        barrier.wait()
        create_index(os_client, settings.index_name)

    with ThreadPoolExecutor(2) as pool:
        list(pool.map(start, range(2)))  # raises if either failed
    assert os_client.indices.exists(index=settings.index_name)


def test_project_commits_even_if_a_transaction_was_open(conn, os_client, index):
    doc = set_document(conn, "/a.md", ["one"])
    conn.execute("select 1")
    project(conn, os_client, index, job(doc))
    assert conn.info.transaction_status == TransactionStatus.IDLE


def test_project_refuses_to_run_inside_a_transaction_block(conn, os_client, index):
    """The row lock would outlive the call, so this must fail before anything is written."""
    doc = set_document(conn, "/a.md", ["one"])
    with pytest.raises(psycopg.ProgrammingError), conn.transaction():
        project(conn, os_client, index, job(doc))
    assert index_contents(os_client, index) == set()


@pytest.mark.parametrize("state", ["indexed", "purged"])
def test_document_is_locked_until_opensearch_has_answered(
    conn, os_client, index, settings, monkeypatch, state
):
    doc = set_document(conn, "/a.md", ["one"])
    conn.execute("update documents set state = %s", (state,))
    locked = []
    delete_by_query = os_client.delete_by_query  # the last write in both cases

    def spy(*args, **kwargs):
        response = delete_by_query(*args, **kwargs)
        with connect(settings) as other:
            sql = "select id from documents where id = %s for update skip locked"
            locked.append(other.execute(sql, (doc,)).fetchone() is None)
        return response

    monkeypatch.setattr(os_client, "delete_by_query", spy)
    project(conn, os_client, index, job(doc))
    assert locked == [True]


def test_rebuild_waits_for_a_running_projection(conn, os_client, index, settings, monkeypatch):
    """Otherwise a write between deleting and creating the index would create it without our
    mapping."""
    doc = set_document(conn, "/a.md", ["one"])
    blocked = []
    bulk = os_client.bulk

    def index_uuid():
        return os_client.indices.get_settings(index=index)[index]["settings"]["index"]["uuid"]

    before = index_uuid()

    def spy(*args, **kwargs):
        with connect(settings) as other:
            other.execute("set lock_timeout = '200ms'")
            other.commit()
            with pytest.raises(psycopg.errors.LockNotAvailable):
                rebuild(other, os_client, index)
            blocked.append(True)
        return bulk(*args, **kwargs)

    monkeypatch.setattr(os_client, "bulk", spy)
    project(conn, os_client, index, job(doc))
    assert blocked == [True]
    assert index_uuid() == before  # the rebuild waited before touching the index
    assert len(index_contents(os_client, index)) == 1


def test_missing_index_fails_and_is_not_created_by_the_write(conn, os_client, settings):
    doc = set_document(conn, "/a.md", ["one"])
    with pytest.raises(ProjectionError, match="does not exist"):
        project(conn, os_client, settings.index_name, job(doc))
    assert not os_client.indices.exists(index=settings.index_name)


def test_rejected_chunk_fails_without_revealing_content(conn, os_client, index):
    """OpenSearch refuses the over-long access entry of every chunk, but answers 200."""
    doc = set_document(conn, "/a.md", ["quokka"], ["group:" + "z" * 40000], title="Heronbill")
    with pytest.raises(ProjectionError) as e:
        project(conn, os_client, index, job(doc))
    assert str(doc) in str(e.value)
    assert not any(word in str(e.value) for word in ("quokka", "Heronbill", "zzz"))
    assert conn.info.transaction_status == TransactionStatus.IDLE


def test_newer_version_in_the_index_is_an_error(conn, os_client, index):
    doc = set_document(conn, "/a.md", ["one"])
    conn.execute("update documents set version = 5")
    project(conn, os_client, index, job(doc))
    conn.execute("update documents set version = 4")
    with pytest.raises(ProjectionError, match="version_conflict"):
        project(conn, os_client, index, job(doc))


@pytest.mark.parametrize(
    "bad",
    [
        {"failures": [{"cause": {"reason": "quokka"}}]},
        {"version_conflicts": 1},
        {"timed_out": True},
    ],
)
def test_incomplete_delete_is_an_error(conn, os_client, index, monkeypatch, bad):
    doc = set_document(conn, "/a.md", ["one"])
    project(conn, os_client, index, job(doc))
    purge_documents(conn, [doc])
    response = {"total": 1, "deleted": 1, "version_conflicts": 0, "timed_out": False}
    monkeypatch.setattr(
        os_client, "delete_by_query", lambda **_: {**response, "failures": [], **bad}
    )
    with pytest.raises(ProjectionError) as e:
        project(conn, os_client, index, job(doc))
    assert "quokka" not in str(e.value)


def test_large_document_is_sent_in_batches_and_repaired_after_a_failure(
    conn, os_client, index, monkeypatch
):
    old = set_document(conn, "/big.md", [f"old {i}" for i in range(20)])
    project(conn, os_client, index, job(old))
    doc = set_document(conn, "/big.md", [f"chunk {i} " + "word " * 230 for i in range(8700)])
    sizes = []
    bulk = os_client.bulk

    def failing_bulk(body, **kwargs):
        if len(sizes) == 2:
            raise OpenSearchConnectionError("N/A", "sent: chunk 5 word", OSError("chunk 5 word"))
        sizes.append(len(body.encode()))
        return bulk(body=body, **kwargs)

    monkeypatch.setattr(os_client, "bulk", failing_bulk)
    with pytest.raises(ProjectionError, match="ConnectionError") as e:
        project(conn, os_client, index, job(doc))
    assert "chunk 5" not in "".join(traceback.format_exception(e.value))
    assert len(sizes) == 2 and max(sizes) <= kb.search.index.MAX_BATCH_BYTES
    assert 0 < len(index_contents(os_client, index)) < 8700

    monkeypatch.setattr(os_client, "bulk", bulk)
    project(conn, os_client, index, job(doc))
    assert index_contents(os_client, index) == postgres_contents(conn)

    purge_documents(conn, [doc])
    project(conn, os_client, index, job(doc))
    assert index_contents(os_client, index) == set()
