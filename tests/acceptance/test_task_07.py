"""Acceptance tests for Task 7: projecting documents into OpenSearch."""

from kb.access.apply import purge_documents
from kb.search.index import create_index, index_contents, project, rebuild
from kb.storage.db import document_id
from kb.storage.jobs import Job


def add_document(conn, path, chunks, access, state="indexed"):
    doc = document_id("docs", path)
    conn.execute(
        "insert into documents (id, connection, source_id, title, link, state, access)"
        " values (%s, 'docs', %s, 'Heronbill report', %s, %s, %s)",
        (doc, path, "file://" + path, state, access),
    )
    for ordinal, text in enumerate(chunks):
        conn.execute("insert into chunks values (%s, %s, %s)", (doc, ordinal, text))
    return doc


def project_job(doc):
    return Job(id=1, kind="project", document_id=doc, attempts=0)


def hits(os_client, index, word):
    """The number of index entries that contain the word in their title or text."""
    os_client.indices.refresh(index=index)
    query = {"multi_match": {"query": word, "fields": ["title", "text"]}}
    return os_client.count(index=index, body={"query": query})["count"]


def test_AT_7_1_the_index_can_be_deleted_and_rebuilt_with_identical_contents(
    conn, os_client, settings
):
    """Architecture: Postgres is the source of truth, OpenSearch is a rebuildable copy."""
    index = settings.index_name
    create_index(os_client, index)
    a = add_document(conn, "/corp/a.md", ["alpha one", "alpha two"], ["group:b", "group:a"])
    b = add_document(conn, "/corp/b.md", ["beta one"], ["user:ana"])
    gone = add_document(conn, "/corp/gone.md", ["gamma one"], ["group:a"])
    purge_documents(conn, [gone])
    for doc in (a, b, gone):
        project(conn, os_client, index, project_job(doc))
    before = index_contents(os_client, index)
    assert before == {
        (str(a), 0, "alpha one", ("group:a", "group:b")),
        (str(a), 1, "alpha two", ("group:a", "group:b")),
        (str(b), 0, "beta one", ("user:ana",)),
    }

    os_client.indices.delete(index=index)
    conn.execute("delete from jobs")
    assert rebuild(conn, os_client, index) == 3
    assert index_contents(os_client, index) == set()
    queued = conn.execute("select id, kind, document_id, attempts from jobs").fetchall()
    assert {(j["kind"], j["document_id"]) for j in queued} == {
        ("project", a),
        ("project", b),
        ("project", gone),
    }
    for job in queued:
        project(conn, os_client, index, Job(**job))
    assert index_contents(os_client, index) == before


def test_AT_7_2_a_delayed_job_cannot_bring_back_a_purged_document(conn, os_client, settings):
    """Sync: purged documents leave a marker, so a delayed job can't bring them back."""
    index = settings.index_name
    create_index(os_client, index)
    doc = add_document(conn, "/corp/a.md", ["quokka one", "quokka two"], ["group:a"])
    delayed = project_job(doc)
    project(conn, os_client, index, delayed)
    assert hits(os_client, index, "quokka") == 2
    purge_documents(conn, [doc])
    project(conn, os_client, index, project_job(doc))
    project(conn, os_client, index, delayed)
    assert index_contents(os_client, index) == set()


def test_AT_7_3_a_purged_documents_text_is_gone_from_the_index(conn, os_client, settings):
    """Goal 6: marking an indexed file private purges its content from the index."""
    index = settings.index_name
    create_index(os_client, index)
    secret = add_document(conn, "/corp/hr/a.md", ["the quokka salary", "more quokka"], ["group:a"])
    other = add_document(conn, "/corp/b.md", ["an ordinary note"], ["group:a"])
    for doc in (secret, other):
        project(conn, os_client, index, project_job(doc))
    assert hits(os_client, index, "quokka") == 2
    assert hits(os_client, index, "heronbill") == 3

    purge_documents(conn, [secret])
    project(conn, os_client, index, project_job(secret))
    assert hits(os_client, index, "quokka") == 0
    assert hits(os_client, index, "heronbill") == 1
    assert index_contents(os_client, index) == {(str(other), 0, "an ordinary note", ("group:a",))}
