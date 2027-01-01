"""Make sure the tests talk to this project's Compose services and nothing else.

The fixtures drop and recreate a database, so a port that merely answers is not enough.
"""

import subprocess
from collections.abc import Callable
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TARGETS = {"postgres": 5432, "opensearch": 9200}


class ServiceMismatch(Exception):
    pass


def parse_port(output: str) -> int | None:
    """Host port from `docker compose port` output such as '127.0.0.1:5433'."""
    _, sep, port = output.strip().rpartition(":")
    return int(port) or None if sep and port.isdigit() else None


def published_port(service: str, target: int) -> int | None:
    result = subprocess.run(
        ["docker", "compose", "port", service, str(target)],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=False,
    )
    return parse_port(result.stdout) if result.returncode == 0 else None


def verify_ports(
    pg_port: int, os_port: int, lookup: Callable[[str, int], int | None] = published_port
) -> None:
    """Raise ServiceMismatch unless both ports are the ones Compose publishes."""
    for service, wanted in (("postgres", pg_port), ("opensearch", os_port)):
        actual = lookup(service, TARGETS[service])
        if actual is None:
            raise ServiceMismatch(
                f"Compose service {service!r} is not running (docker compose up -d --wait)"
            )
        if actual != wanted:
            raise ServiceMismatch(
                f"tests would use {service} port {wanted}, but Compose publishes it on {actual}; "
                "refusing to connect (set KB_PG_PORT / KB_OS_PORT in .env)"
            )
