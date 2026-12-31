import pytest
from service_guard import ServiceMismatch, parse_port, verify_ports


def lookup_for(published):
    return lambda service, target: published.get(service)


def test_matching_ports_pass():
    verify_ports(5433, 9200, lookup_for({"postgres": 5433, "opensearch": 9200}))


def test_different_postgres_port_is_refused():
    with pytest.raises(ServiceMismatch, match="5432.*5433"):
        verify_ports(5432, 9200, lookup_for({"postgres": 5433, "opensearch": 9200}))


def test_different_opensearch_port_is_refused():
    with pytest.raises(ServiceMismatch, match="opensearch"):
        verify_ports(5433, 9201, lookup_for({"postgres": 5433, "opensearch": 9200}))


def test_service_not_running_is_refused():
    with pytest.raises(ServiceMismatch, match="not running"):
        verify_ports(5433, 9200, lookup_for({"opensearch": 9200}))


@pytest.mark.parametrize(
    ("output", "expected"),
    [("127.0.0.1:5433\n", 5433), ("0.0.0.0:9200", 9200), ("", None), (":0", None), ("junk", None)],
)
def test_parse_port(output, expected):
    assert parse_port(output) == expected
