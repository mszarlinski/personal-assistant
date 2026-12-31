from kb.db import document_id, migrate


def test_migrate_twice_is_harmless(conn):
    migrate(conn)
    migrate(conn)
    assert conn.execute("select count(*) n from documents").fetchone()["n"] == 0


def test_opensearch_is_reachable(os_client):
    assert os_client.info()["version"]["number"].startswith("3.")


def test_document_id_is_stable():
    assert document_id("files", "/a/b.md") == document_id("files", "/a/b.md")
    assert document_id("files", "/a/b.md") != document_id("other", "/a/b.md")
