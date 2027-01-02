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


@pytest.mark.parametrize(
    "first, second",
    [
        ("Gdańsk", "Gdańska"),
        ("Warszawa", "Warszawie"),
        ("Jan Nowak", "Janem Nowakiem"),
        ("WARSZAWA", "Warszawie"),
        ("GDAŃSKA", "Gdańsk"),
        ("Faktura", "faktury"),
        ("FAKTURA", "fakturami"),
        ("UMOWY", "umowa"),
        ("Hasła", "hasło"),
        ("expense", "expenses"),
        ("office", "offices"),
        ("date", "dates"),
        ("part", "parts"),
        ("leave", "leaves"),
        ("Offices", "OFFICE"),
        ("party", "parties"),
    ],
)
def test_names_capitals_and_plurals(world, first, second):
    add, found = world
    add("other", "Nothing to do with it.")
    add("first", f"{first}: 7.")
    add("second", f"{second}: 7.")
    assert found(first) == ["first", "second"]
    assert found(second) == ["second", "first"]


def test_a_name_in_lower_case_finds_at_least_the_same_form(world):
    """The dictionary knows names only with a capital."""
    add, found = world
    add("base form", "Gdańsk leży nad morzem.")
    add("same form", "Widok Gdańska.")
    assert found("gdańska") == ["same form"]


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


# Amounts


@pytest.mark.parametrize(
    "amounts",
    [
        ["298,08", "298.08"],
        ["1 234,56", "1\u00a0234,56", "1\u202f234,56", "1234,56", "1,234.56", "1234.56"],
        ["12 345 678,90", "12,345,678.90", "12345678.90"],
    ],
    ids=lambda amounts: amounts[0],
)
def test_an_amount_matches_however_it_is_written(world, amounts):
    add, found = world
    for amount in amounts:
        add(f"text {amount!a}", f"Do zapłaty: {amount} zł.")
        add(f"Kwota {amount}", "Nothing else.")
    for amount in amounts:
        assert len(found(amount)) == 2 * len(amounts), amount


def test_an_amount_is_found_next_to_its_currency(world):
    add, found = world
    written = ["298,08 zł", "298,08zł", "298,08zl", "298.08PLN", "€298.08", "298,08€", "PLN298,08"]
    names = "abcdefg"
    for name, amount in zip(names, written, strict=True):
        add(name, f"Do zapłaty {amount}.")
    add("thousands", "Do zapłaty 1 298,08zł.")
    add("other", "Do zapłaty 298,09.")
    for query in ("298,08", "298.08", "298,08zł", "298,08 zł", "298.08PLN", "€298.08"):
        assert set(names) <= set(found(query)), query
        assert "other" not in found(query), query
    assert found("1298.08") == found("1 298,08zł")[:1] == ["thousands"]


@pytest.mark.parametrize(
    "code", ["FV2026", "A4", "3.5mm", "UM/2026/17", "FV2026/01", "v1.12.34", "1.12.34b", "B12.5"]
)
def test_codes_are_indexed_and_found_as_written(world, os_client, settings, code):
    add, found = world
    add("code", f"Symbol {code}, rolka.")
    add("other", "Symbol inny.")
    assert found(code) == ["code"]
    for analyzer in ("folded", "forms", "folded_query", "forms_query"):
        words = [word for [word] in analyze(os_client, settings, code, analyzer)]
        assert words == code.lower().split("/"), analyzer


def test_a_quantity_before_a_price_hides_neither(world):
    """In a row of an invoice, `2 180,00` can be two numbers or one."""
    add, found = world
    add("row", "Gaśnica 2 180,00 360,00")
    for amount in ("180,00", "180.00", "360.00", "2180.00"):
        assert found(amount) == ["row"], amount


def test_amounts_of_an_invoice_in_a_pdf(world):
    add, found = world
    add("invoice", *chunk(parse("faktura.pdf", (DATA / "faktura.pdf").read_bytes()).text))
    for amount in ("298.08", "298,08", "242.34", "82.34", "160.00"):
        assert found(amount) == ["invoice"], amount


def test_other_numbers_stay_as_they_are(os_client, settings):
    text = "31.01.2026 1.12.34 1,5 2,125 10,20,30 1.234 2026 12:30 12.50"
    for analyzer in ("folded", "forms", "folded_query", "forms_query"):
        words = [word for [word] in analyze(os_client, settings, text, analyzer)]
        assert " ".join(words).replace("12 30", "12:30") == text


def test_dates_and_versions_are_found_as_written(world):
    add, found = world
    add("date", "Termin: 31.01.2026.")
    add("version", "Wersja 1.12.34, nie 1.12.")
    assert found("31.01.2026") == ["date"]
    assert found("1.12.34") == ["version"]
    assert found("01.2026") == found("12.34") == []
