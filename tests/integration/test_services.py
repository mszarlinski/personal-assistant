from kb.storage.db import document_id, migrate


def test_migrate_twice_is_harmless(conn):
    migrate(conn)
    migrate(conn)
    assert conn.execute("select count(*) n from documents").fetchone()["n"] == 0


def test_opensearch_is_reachable(os_client):
    assert os_client.info()["version"]["number"].startswith("3.")


def test_opensearch_does_not_record_queries(os_client):
    """Query Insights is on by default and stores the text of searches. compose.yaml turns it off."""
    found = os_client.cluster.get_settings(
        params={"include_defaults": "true", "flat_settings": "true"}
    )
    active = {**found["defaults"], **found["persistent"], **found["transient"]}
    prefix = "search.insights.top_queries."
    names = ["latency.enabled", "cpu.enabled", "memory.enabled", "exporter.type"]
    assert {name: active[prefix + name] for name in names} == {
        "latency.enabled": "false",
        "cpu.enabled": "false",
        "memory.enabled": "false",
        "exporter.type": "none",
    }


def test_document_id_is_stable():
    assert document_id("files", "/a/b.md") == document_id("files", "/a/b.md")
    assert document_id("files", "/a/b.md") != document_id("other", "/a/b.md")
