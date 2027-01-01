import threading

import psycopg
import pytest

from kb.storage.db import connect, migrate


def test_concurrent_migrations_all_succeed(empty_db):
    workers = 8
    barrier = threading.Barrier(workers)
    errors = []

    def run():
        try:
            with connect(empty_db) as c:
                barrier.wait(timeout=10)
                migrate(c)
        except (psycopg.Error, threading.BrokenBarrierError) as e:
            errors.append(e)

    threads = [threading.Thread(target=run) for _ in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not errors, errors
    with connect(empty_db) as c:
        assert c.execute("select count(*) n from documents").fetchone()["n"] == 0


@pytest.mark.parametrize("autocommit", [False, True])
def test_migrate_works_on_either_connection_mode(empty_db, autocommit):
    with connect(empty_db) as c:
        c.autocommit = autocommit
        migrate(c)
        migrate(c)
