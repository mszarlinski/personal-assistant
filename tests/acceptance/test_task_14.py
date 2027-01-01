"""Acceptance tests for Task 14: word forms in English and Polish."""

import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import pytest
from opensearchpy.exceptions import OpenSearchException
from psycopg.types.json import Jsonb

from kb.access.private_rules import PrivateRules
from kb.search.index import create_index, index_contents, project
from kb.search.query import search
from kb.storage.db import document_id
from kb.storage.jobs import Job, enqueue
from kb.worker import run_worker

POLISH = [
    "faktura faktury fakturze fakturę faktur fakturami",
    "umowa umowy umowie umowę umów",
    "urlop urlopu urlopy urlopów urlopem",
    "pracownik pracownika pracownicy pracowników",
    "hasło hasła haseł hasłem",
    "sieć sieci siecią",
]
ENGLISH = ["invoice invoices", "policy policies"]


@pytest.fixture
def world(conn, os_client, settings):
    """ana is in staff and bruno isn't; the private rules are empty."""
    for user, group in {"ana": "staff", "bruno": "visitors"}.items():
        conn.execute("insert into users values (%s, %s)", (user, f"{user}@example.com"))
        conn.execute("insert into memberships values (%s, %s)", (user, group))
    rules = PrivateRules.parse("private:\n  files: []")
    conn.execute("insert into config values ('private', %s, 1)", (Jsonb(rules.to_json()),))
    conn.commit()
    return conn, os_client, settings.index_name


def store(conn, name, title, text):
    """An indexed document that only the group staff may see."""
    doc = document_id("docs", f"/corp/{name}.md")
    conn.execute(
        "insert into documents (id, connection, source_id, title, link, state, access)"
        " values (%s, 'docs', %s, %s, %s, 'indexed', '{group:staff}')",
        (doc, f"/corp/{name}.md", title, f"file:///corp/{name}.md"),
    )
    conn.execute("insert into chunks values (%s, 0, %s)", (doc, text))
    conn.commit()
    return doc


def add(world, name, title, text):
    conn, os_client, index = world
    doc = store(conn, name, title, text)
    project(conn, os_client, index, Job(id=1, kind="project", document_id=doc, attempts=0))


def found(world, user, query):
    """The names of the documents found, best match first."""
    conn, os_client, index = world
    results = search(conn, os_client, index, user, query, limit=50)
    return [r.link.removeprefix("file:///corp/").removesuffix(".md") for r in results]


def check_every_pair(world, forms):
    """Each form finds the documents holding any of the forms, in a title or a text, whichever way
    accents are stored or typed, and nothing else."""
    create_index(world[1], world[2])
    # Words that begin like the tested ones but have nothing to do with them.
    similar = "Faktycznie umowny, uroda, pracownia, hasać, sieczka, police, invoke."
    add(world, "other", "Kalendarz", similar)
    expected = set()
    for form in forms:
        for accents in ("NFC", "NFD"):
            word = unicodedata.normalize(accents, form)
            add(world, f"{form}-title-{accents}", f"Notatka {word}", "Bez uwag.")
            add(world, f"{form}-text-{accents}", "Notatka", f"W piątek {word} w biurze.")
            expected |= {f"{form}-title-{accents}", f"{form}-text-{accents}"}
    missed = {
        (form, accents): sorted(expected ^ names)
        for form in forms
        for accents in ("NFC", "NFD")
        if (names := set(found(world, "ana", unicodedata.normalize(accents, form)))) != expected
    }
    assert missed == {}


@pytest.mark.parametrize("group", POLISH, ids=lambda g: g.split()[0])
def test_AT_14_1_any_polish_form_finds_the_others(world, group):
    """Languages: a search for `faktura` also finds `faktury` and `fakturze`."""
    check_every_pair(world, group.split())


@pytest.mark.parametrize("group", ENGLISH, ids=lambda g: g.split()[0])
def test_AT_14_2_singular_and_plural_find_each_other(world, group):
    """Languages: word forms match in both languages, and `invoice` finds `invoices`."""
    check_every_pair(world, group.split())


@pytest.mark.parametrize("place", ["title", "text"])
@pytest.mark.parametrize("group", POLISH + ENGLISH, ids=lambda g: g.split()[0])
def test_AT_14_3_the_exact_word_ranks_first(world, group, place):
    """Languages: word forms match, keeping exact matches ranked first. The documents differ only
    in the form of the word."""
    create_index(world[1], world[2])
    forms = group.split()
    for form in forms:
        if place == "title":
            add(world, form, f"Notatka {form}", "Bez uwag.")
        else:
            add(world, form, "Notatka", f"W piątek {form} w biurze.")
    for form in forms:
        names = found(world, "ana", form)
        assert names[:1] == [form]
        assert sorted(names) == sorted(forms)


# What step 1 created, copied here so that later changes to the code don't change it.
STEP_1_INDEX = {
    "settings": {
        "number_of_shards": 1,
        "number_of_replicas": 0,
        "analysis": {
            "char_filter": {
                "accents": {
                    "type": "pattern_replace",
                    "pattern": "[\\u0300-\\u036f]",
                    "replacement": "",
                }
            },
            "analyzer": {
                "folded": {
                    "type": "custom",
                    "char_filter": ["accents"],
                    "tokenizer": "standard",
                    "filter": ["lowercase", "asciifolding"],
                }
            },
        },
    },
    "mappings": {
        "dynamic": "strict",
        "properties": {
            "document_id": {"type": "keyword"},
            "ordinal": {"type": "integer"},
            "doc_version": {"type": "long"},
            "access": {"type": "keyword"},
            "title": {"type": "text", "analyzer": "folded"},
            "text": {"type": "text", "analyzer": "folded"},
        },
    },
}


@contextmanager
def worker(settings):
    """A running worker, and a function that waits until a condition holds."""
    stop = threading.Event()

    def until(condition, problem):
        deadline = time.monotonic() + 30
        while not condition():
            assert not running.done(), "the worker ended"
            assert time.monotonic() < deadline, f"{problem} within 30 s"
            time.sleep(0.2)

    with ThreadPoolExecutor(1) as pool:
        running = pool.submit(run_worker, settings, stop, 0.3)
        try:
            yield until
        finally:
            stop.set()
        running.result(timeout=30)


def test_AT_14_4_starting_the_worker_rebuilds_an_index_from_step_1(world, settings):
    """Architecture: OpenSearch is a rebuildable copy. An outdated index is rebuilt when the
    worker starts, and search then works. An index that is up to date is left alone."""
    conn, os_client, index = world
    os_client.indices.create(index=index, body=STEP_1_INDEX)
    texts = {"bill": "Zapłacono dwie faktury.", "rules": "Our travel policies changed."}
    for name, text in texts.items():
        doc = store(conn, name, "Notatka", text)
        source = {
            "document_id": str(doc),
            "ordinal": 0,
            "doc_version": 1,
            "access": ["group:staff"],
            "title": "Notatka",
            "text": text,
        }
        os_client.index(
            index=index, id=f"{doc}:0", body=source, version=1, version_type="external_gte"
        )
    before = index_contents(os_client, index)
    assert len(before) == 2

    def finds(query, name):
        try:
            return found(world, "ana", query) == [name]
        except OpenSearchException:
            return False  # the index is being replaced

    with worker(settings) as until:  # other forms of the words
        until(
            lambda: finds("faktura", "bill") and finds("policy", "rules"),
            "the index was not rebuilt",
        )

    assert index_contents(os_client, index) == before
    assert found(world, "ana", "faktury") == ["bill"]
    assert found(world, "bruno", "faktury") == []

    def uuid():
        return os_client.indices.get_settings(index=index)[index]["settings"]["index"]["uuid"]

    rebuilt = uuid()
    enqueue(conn, "project", store(conn, "later", "Notatka", "Podpisano umowę."))
    conn.commit()
    with worker(settings) as until:
        until(lambda: finds("umowa", "later"), "the new document was not indexed")
    assert uuid() == rebuilt, "the second start rebuilt the index again"

    from kb.search.index import index_is_current

    assert index_is_current(os_client, index)
    os_client.indices.delete(index=index)
    os_client.indices.create(index=index, body=STEP_1_INDEX)
    assert not index_is_current(os_client, index)
