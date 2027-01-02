"""Words match in any of their forms, in English and Polish."""

import unicodedata
from pathlib import Path

import pytest
from psycopg.types.json import Jsonb

from kb.access.private_rules import PrivateRules
from kb.ingest.content import chunk, parse
from kb.search.index import create_index, project
from kb.search.query import MAX_QUERY, search
from kb.storage.db import document_id
from kb.storage.jobs import Job

DATA = Path(__file__).resolve().parents[1] / "data"


@pytest.fixture
def world(conn, os_client, settings):
    """Functions that index a document and that return the titles found."""
    create_index(os_client, settings.index_name)
    conn.execute("insert into users values ('ana', 'ana@example.com')")
    conn.execute("insert into memberships values ('ana', 'everyone')")
    rules = Jsonb(PrivateRules([], []).to_json())
    conn.execute("insert into config values ('private', %s, 1)", (rules,))

    def add(title, *chunks):
        doc = document_id("docs", title)
        conn.execute(
            "insert into documents (id, connection, source_id, title, link, state, access)"
            " values (%s, 'docs', %s, %s, 'file:///x', 'indexed', '{group:everyone}')",
            (doc, f"/{title}", title),
        )
        for ordinal, text in enumerate(chunks):
            conn.execute("insert into chunks values (%s, %s, %s)", (doc, ordinal, text))
        job = Job(id=1, kind="project", document_id=doc, attempts=0)
        project(conn, os_client, settings.index_name, job)

    def found(query):
        results = search(conn, os_client, settings.index_name, "ana", query, 50)
        return [r.title for r in results]

    return add, found


def analyze(os_client, settings, text, analyzer="forms"):
    """The words that the index keeps for a text, as a list for each place in it."""
    create_index(os_client, settings.index_name)
    body = {"analyzer": analyzer, "text": text}
    places = {}
    for token in os_client.indices.analyze(index=settings.index_name, body=body)["tokens"]:
        places.setdefault(token["position"], []).append(token["token"])
    return list(places.values())


def test_the_base_forms_of_both_languages(os_client, settings):
    words = "faktury fakturami invoices policies hasłem sieciami"
    bases = ["faktura", "faktura", "invoice", "policy", "haslo", "siec"]
    for found, base in zip(analyze(os_client, settings, words), bases, strict=True):
        assert base in found


@pytest.mark.parametrize("accents", ["NFC", "NFD"])
@pytest.mark.parametrize(
    "file, queries",
    [
        ("faktura.pdf", ["faktury", "fakturze", "przelew", "gaśnicami", "żarówki", "spółką"]),
        ("office-guide.pdf", ["visitor", "door", "staircases", "badges"]),
    ],
)
def test_word_forms_in_the_text_of_a_pdf(world, file, queries, accents):
    add, found = world
    parsed = parse(file, (DATA / file).read_bytes())
    add("PDF", *(unicodedata.normalize(accents, c) for c in chunk(parsed.text)))
    add("other", "Nothing to do with it.")
    for query in queries:
        assert found(unicodedata.normalize(accents, query)) == ["PDF"], query


@pytest.mark.parametrize("word", ["mam", "są", "i", "漢"])
def test_the_longest_query_is_not_too_much_for_opensearch(world, word):
    """Some words have several base forms, and each of them is looked up."""
    add, found = world
    add("match", f"{word} invoice")
    space = "" if word == "漢" else " "
    query = (f"{word}{space}" * MAX_QUERY)[:MAX_QUERY]
    assert found(query) == ["match"]


def test_every_word_of_a_question_can_have_another_form(world):
    add, found = world
    add("both", "Pracownicy podpisali umowy.")
    add("one", "Umowy leżą w szafie.")
    assert found("umowa pracownika") == ["both", "one"]


def test_a_word_typed_without_accents_finds_at_least_the_same_form(world):
    """The dictionary doesn't know `umowe`. Words with the same letters still match."""
    add, found = world
    add("same form", "Podpisz umowę.")
    add("base form", "To jest umowa.")
    assert found("umowe") == ["same form"]
    assert set(found("umowa")) == {"same form", "base form"}
