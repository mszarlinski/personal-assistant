import unicodedata
from uuid import uuid4

import psycopg
import pytest
from opensearchpy.exceptions import NotFoundError, OpenSearchException
from psycopg.types.json import Jsonb

import kb.search.query
from kb.access.paths import ConfigError
from kb.access.private_rules import PrivateRules
from kb.search.index import create_index, project
from kb.search.query import (
    MAX_QUERY,
    SNIPPET,
    InvalidQuery,
    UnknownUser,
    _snippet,
    search,
)
from kb.storage.db import connect, document_id
from kb.storage.jobs import Job


class World:
    """A small company: ana is in finance and everyone, bruno only in everyone."""

    def __init__(self, conn, os_client, index_name):
        self.conn, self.os_client, self.index_name = conn, os_client, index_name
        create_index(os_client, index_name)
        for user, groups in {"ana": ["finance", "everyone"], "bruno": ["everyone"]}.items():
            self.sql("insert into users values (%s, %s)", user, f"{user}@example.com")
            for group in groups:
                self.sql("insert into memberships values (%s, %s)", user, group)
        self.store_private_rules_only()

    def sql(self, statement, *params):
        """Change Postgres only; the index is not told."""
        self.conn.execute(statement, params)
        self.conn.commit()

    def store_private_rules_only(self, *entries):
        rules = PrivateRules.parse(f"private:\n  files: {list(entries)}")
        self.store_private_body(rules.to_json())

    def store_private_body(self, body):
        self.sql("delete from config where kind = 'private'")
        self.sql("insert into config values ('private', %s, 1)", Jsonb(body))

    def index(self, name, *chunks, access=("group:everyone",), title=None):
        """Store a document and project it; returns its ID."""
        path = f"/corp/{name}"
        doc = document_id("docs", path)
        self.sql(
            "insert into documents (id, connection, source_id, title, link, state, access)"
            " values (%s, 'docs', %s, %s, %s, 'indexed', %s)",
            doc,
            path,
            title or name.removesuffix(".md"),
            f"file://{path}",
            list(access),
        )
        for ordinal, text in enumerate(chunks):
            self.sql("insert into chunks values (%s, %s, %s)", doc, ordinal, text)
        job = Job(id=1, kind="project", document_id=doc, attempts=0)
        project(self.conn, self.os_client, self.index_name, job)
        return str(doc)

    def search(self, user, query, limit=10, os_client=None):
        client = os_client or self.os_client
        return search(self.conn, client, self.index_name, user, query, limit)

    def audit(self):
        return self.conn.execute("select * from audit order by id").fetchall()


@pytest.fixture
def world(conn, os_client, settings):
    return World(conn, os_client, settings.index_name)


class FakeOpenSearch:
    """Runs `before(page)` and returns prepared pages of (document ID, ordinal)."""

    def __init__(self, pages, before=lambda page: None, **response):
        self.pages, self.before, self.response = pages, before, response

    def search(self, index, body):
        page = body["from"] // body["size"]
        self.before(page)
        hits = [{"_source": {"document_id": d, "ordinal": o}} for d, o in self.pages[page]]
        ok = {"timed_out": False, "_shards": {"failed": 0}, "hits": {"hits": hits}}
        return ok | self.response


def full_page(*docs):
    """The given documents, then enough unknown ones to make search ask for another page."""
    return [(d, 0) for d in docs] + [(str(uuid4()), 0) for _ in range(50 - len(docs))]


def titles(results):
    return [r.title for r in results]


def test_result_fields_come_from_the_document(world):
    doc = world.index("a.md", "the budget", title="Plan")
    [result] = world.search("ana", "budget")
    assert (result.document_id, result.title, result.link) == (doc, "Plan", "file:///corp/a.md")
    assert (result.snippet, result.connection) == ("the budget", "docs")


def test_revoked_in_postgres_but_stale_in_opensearch(world):
    world.index("a.md", "budget", access=["group:finance"])
    assert titles(world.search("ana", "budget")) == ["a"]
    world.sql("delete from memberships where user_id='ana' and group_id='finance'")
    assert world.search("ana", "budget") == []


def test_access_list_changed_in_postgres_only(world):
    world.index("a.md", "budget")
    world.sql("update documents set access = '{group:finance}'")
    assert titles(world.search("ana", "budget")) == ["a"]
    assert world.search("bruno", "budget") == []


def test_access_by_user_and_by_nobody(world):
    world.index("a.md", "budget", access=["user:bruno"])
    world.index("b.md", "budget", access=[])
    assert titles(world.search("bruno", "budget")) == ["a"]
    assert world.search("ana", "budget") == []


def test_private_rule_applies_even_if_nothing_was_purged(world):
    world.index("a.md", "budget", access=["group:everyone"])
    world.store_private_rules_only("**/a.md")
    assert world.search("ana", "budget") == []


def test_no_private_rules_means_no_results(world):
    world.index("a.md", "budget")
    world.sql("delete from config")
    assert world.search("ana", "budget") == []


def test_unreadable_private_rules_are_an_error_that_names_no_path(world):
    world.index("a.md", "budget")
    world.store_private_body({"files": [{"entry": "corp/quokka"}], "drive": []})
    with pytest.raises(ConfigError) as error:
        world.search("ana", "budget")
    assert "quokka" not in str(error.value)
    assert world.audit() == []


@pytest.mark.parametrize(
    "change",
    [
        "update documents set state = 'pending'",
        "update documents set state = 'skipped'",
        "update documents set state = 'failed'",
        "update documents set state = 'purged'",
        "update documents set source_id = null",
        "delete from chunks",
        "delete from documents",
    ],
)
def test_document_that_postgres_cannot_confirm_is_dropped(world, change):
    world.index("a.md", "budget")
    assert titles(world.search("ana", "budget")) == ["a"]
    world.sql(change)
    assert world.search("ana", "budget") == []
    assert world.audit()[-1]["dropped"] == 1


def test_dropped_results_are_replaced(world):
    for i in range(60):
        world.index(f"top{i}.md", "budget", access=["group:finance"], title="budget")
    for i in range(5):
        world.index(f"low{i}.md", "one budget among many other words", title="note")
    world.sql("update documents set access = '{}' where title = 'budget'")
    assert titles(world.search("ana", "budget", limit=5)) == ["note"] * 5
    assert world.audit()[-1]["dropped"] == 60


def test_text_comes_from_postgres_not_the_index(world):
    world.index("a.md", "budget old secret")
    world.sql("update chunks set text = 'budget new text'")
    world.sql("update documents set title = 'new title'")
    [result] = world.search("ana", "budget")
    assert "old secret" not in result.snippet
    assert (result.snippet, result.title) == ("budget new text", "new title")


def test_change_made_while_opensearch_answers_is_seen(world, empty_db):
    doc = world.index("a.md", "budget", access=["group:finance"])
    with connect(empty_db) as other:

        def revoke(page):
            other.execute("delete from memberships where group_id = 'finance'")
            other.commit()

        assert world.search("ana", "budget", os_client=FakeOpenSearch([[(doc, 0)]], revoke)) == []


def test_change_made_between_pages_removes_an_earlier_result(world, empty_db):
    a, b, c = (world.index(f"{name}.md", "budget") for name in "abc")
    with connect(empty_db) as other:

        def hide_a(page):
            if page == 1:
                other.execute("update documents set access = '{}' where id = %s", (a,))
                other.commit()

        client = FakeOpenSearch([full_page(a, b), [(c, 0)]], hide_a)
        assert titles(world.search("ana", "budget", os_client=client)) == ["b", "c"]
    assert world.audit()[-1]["dropped"] == 49


def test_one_check_never_mixes_old_access_with_new_text(world, empty_db, monkeypatch):
    world.index("a.md", "budget draft", access=["group:finance"])
    original = kb.search.query.load_private
    with connect(empty_db) as other:

        def change_first(conn):  # runs after the check has read the user's groups
            other.execute("delete from memberships where group_id = 'finance'")
            other.execute("update chunks set text = 'budget quokka'")
            other.commit()
            return original(conn)

        monkeypatch.setattr(kb.search.query, "load_private", change_first)
        assert [r.snippet for r in world.search("ana", "budget")] == ["budget draft"]


def test_user_removed_during_the_search(world, empty_db):
    doc = world.index("a.md", "budget")
    with connect(empty_db) as other:

        def remove(page):
            other.execute("delete from users where id = 'ana'")
            other.commit()

        with pytest.raises(UnknownUser):
            world.search("ana", "budget", os_client=FakeOpenSearch([[(doc, 0)]], remove))


def test_an_open_snapshot_of_the_caller_is_not_reused(world, empty_db):
    world.index("a.md", "budget", access=["group:finance"])
    world.conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
    world.conn.execute("select count(*) from memberships")
    with connect(empty_db) as other:
        other.execute("delete from memberships")
    assert world.search("ana", "budget") == []


def test_a_transaction_block_of_the_caller_is_refused(world):
    with pytest.raises(psycopg.ProgrammingError), world.conn.transaction():
        world.search("ana", "budget")


def test_document_that_shows_up_on_two_pages_is_returned_once(world):
    doc = world.index("a.md", "budget", "budget")
    client = FakeOpenSearch([full_page(doc), [(doc, 1)]])
    assert [r.document_id for r in world.search("ana", "budget", os_client=client)] == [doc]
    assert world.audit()[-1]["dropped"] == 49


def test_search_stops_after_ten_pages(world):
    asked = []
    client = FakeOpenSearch([full_page() for _ in range(11)], asked.append)
    assert world.search("ana", "budget", os_client=client) == []
    assert asked == list(range(10))
    assert world.audit()[-1]["dropped"] == 500


@pytest.mark.parametrize("problem", [{"timed_out": True}, {"_shards": {"failed": 1}}])
def test_incomplete_opensearch_response_is_an_error(world, problem):
    doc = world.index("a.md", "budget")
    with pytest.raises(OpenSearchException):
        world.search("ana", "budget", os_client=FakeOpenSearch([[(doc, 0)]], **problem))
    assert world.audit() == []


def test_missing_index_is_an_error(world):
    world.os_client.indices.delete(index=world.index_name)
    with pytest.raises(NotFoundError):
        world.search("ana", "budget")


def test_no_results_without_postgres(world):
    world.index("a.md", "budget")
    world.conn.close()
    with pytest.raises(psycopg.OperationalError):
        world.search("ana", "budget")


def test_no_results_without_an_audit_record(world):
    world.index("a.md", "budget")
    world.sql("alter table audit rename to audit_gone")
    with pytest.raises(psycopg.errors.UndefinedTable):
        world.search("ana", "budget")


def test_one_result_per_document(world):
    world.index("a.md", "budget one", "budget two", "budget three")
    world.index("b.md", "budget four")
    assert sorted(titles(world.search("ana", "budget"))) == ["a", "b"]


def test_chunks_of_one_document_do_not_use_up_the_page(world, monkeypatch):
    world.index("a.md", *["budget"] * 60)
    world.index("b.md", "one budget among many other words")
    calls, original = [], world.os_client.search
    monkeypatch.setattr(
        world.os_client, "search", lambda **kwargs: calls.append(1) or original(**kwargs)
    )
    assert titles(world.search("ana", "budget")) == ["a", "b"]
    assert len(calls) == 1


def test_title_match_ranks_above_body_match(world):
    world.index("a.md", "budget budget budget", title="Notes")
    world.index("b.md", "nothing in particular", title="Budget")
    assert titles(world.search("ana", "budget")) == ["Budget", "Notes"]
    # Also when the word is common in titles and rare in texts.
    for i in range(8):
        world.index(f"plan{i}.md", "nothing in particular", title="invoice plan")
    world.index("note.md", "invoice", title="note")
    assert titles(world.search("ana", "invoice")) == ["invoice plan"] * 8 + ["note"]


def test_equal_scores_are_ordered_by_title(world):
    """Not by ID, which depends on where the files are. Case and accents make no difference."""
    expected = ["Świt", "swit 1", "ŚWIT 2", "świt 3", "Świt 4", "swit 5"]
    for number, title in enumerate(reversed(expected)):
        world.index(f"{number}.md", "budget", title=title)
    assert titles(world.search("ana", "budget")) == expected


def test_limit(world):
    for i in range(3):
        world.index(f"{i}.md", "budget")
    assert len(world.search("ana", "budget", limit=2)) == 2
    assert len(world.search("ana", "budget", limit=50)) == 3
    assert [len(row["returned"]) for row in world.audit()] == [2, 3]
    assert [row["dropped"] for row in world.audit()] == [0, 0]


def test_unknown_user(world):
    world.index("a.md", "budget")
    with pytest.raises(UnknownUser):
        world.search("carla", "budget")


@pytest.mark.parametrize(
    "query, limit, message",
    [
        ("", 10, "the query is empty"),
        (" \n\t", 10, "the query is empty"),
        ("q" * 501, 10, "the query is longer than 500 characters"),
        ("quokka\0", 10, "the query contains an invalid character"),
        ("quokka\ud800", 10, "the query contains an invalid character"),
        ("quokka", 0, "the limit must be between 1 and 50"),
        ("quokka", 51, "the limit must be between 1 and 50"),
    ],
)
def test_invalid_query(world, query, limit, message):
    with pytest.raises(InvalidQuery) as error:
        world.search("ana", query, limit)
    assert str(error.value) == message
    assert world.audit() == []


def test_the_length_limit_applies_after_trimming(world):
    query = "q" * MAX_QUERY
    assert world.search("ana", f"  {query}\n") == []
    assert world.audit()[0]["query"] == query


@pytest.mark.parametrize(
    "query",
    ['"', "*", "AND (", "title:x", "\N{GRINNING FACE}", "z\\", "/x/", "{}"]
    + ["".join(chr(0x4E00 + i) for i in range(MAX_QUERY))],  # the most words a query can hold
)
def test_query_syntax_has_no_meaning(world, query):
    world.index("a.md", "budget")
    assert world.search("ana", query) == []


def test_audit_record(world):
    first = world.index("a.md", "budget budget")
    second = world.index("b.md", "a budget with several more words")
    world.index("c.md", "budget", access=["group:finance"])
    world.sql("update documents set access = '{}' where title = 'c'")
    world.search("ana", " budget ")
    [row] = world.audit()
    assert (row["user_id"], row["query"], row["dropped"]) == ("ana", "budget", 1)
    assert [str(d) for d in row["returned"]] == [first, second]


def test_snippet_surrounds_the_first_query_word(world):
    world.index("a.md", "filler " * 100 + "ŁÓDŹ budget " + "padding " * 50)
    [result] = world.search("ana", "lodz")
    assert "ŁÓDŹ budget" in result.snippet
    assert len(result.snippet) == SNIPPET
    assert result.snippet.index("ŁÓDŹ") == SNIPPET // 2


def test_snippet_edges():
    text = "alpha " + "word " * 100 + "omega"
    assert _snippet(text, "alpha") == text[:SNIPPET]
    assert _snippet(text, "omega") == text[-SNIPPET:]
    assert _snippet(text, "absent") == text[:SNIPPET]
    assert _snippet(text, "absent omega alpha") == text[-SNIPPET:]
    assert _snippet(text, "alph") == text[:SNIPPET]
    assert _snippet("short", "short") == "short"
    # Part of a longer word is not a match, as in the index.
    text = "budgets " + "word " * 100 + "budget"
    assert _snippet(text, "budget") == text[-SNIPPET:]


@pytest.mark.parametrize(
    "query, text, found",
    [
        ("faktura", "dwie faktury", "faktury"),
        ("umową", "nowa umowa", "umowa"),
        ("pracownika", "nasi pracownicy", "pracownicy"),
        ("zażółcone", "ma ZAŻÓŁCENIE", "ZAŻÓŁCENIE"),
        ("policies", "the policy", "policy"),
        ("absent invoice", "two invoices", "invoices"),
        # The exact word is better, wherever it is, and even if it comes later in the query.
        ("faktura", "faktury, potem faktura", "faktura"),
        ("faktura umowa", "faktury, potem umowa", "umowa"),
    ],
)
def test_snippet_surrounds_another_form_of_a_query_word(query, text, found):
    snippet = _snippet("filler " * 100 + text + " padding" * 50, query)
    assert snippet.rindex(found) == SNIPPET // 2


def test_snippet_prefers_the_exact_word_at_the_very_start():
    text = "Faktura " + "word " * 100 + "faktury"
    assert _snippet(text, "faktura") == text[:SNIPPET]


def test_snippet_does_not_guess_from_a_few_letters():
    text = "start " + "word " * 100 + "into together"
    for query in ("in", "tog", "toga", "togetherness"):
        assert _snippet(text, query) == text[:SNIPPET]


@pytest.mark.parametrize(
    "text, query, found",
    [
        ("Crème BRÛLÉE", "brulee", "BRÛLÉE"),
        ("Ærø straße", "strasse", "straße"),
        ("we don't stop", "don't", "don't"),
        ("it costs 3.5 today", "3.5", "3.5"),
        ("see example.com now", "example.com", "example.com"),
    ],
)
def test_snippet_finds_words_as_the_index_does(world, text, query, found):
    world.index("a.md", "filler " * 100 + text + " padding" * 50)
    [result] = world.search("ana", query)
    assert result.snippet.index(found) == SNIPPET // 2


@pytest.mark.parametrize(
    "words, plain", [("café", "cafe"), ("zażółć gęślą jaźń", "zazolc gesla jazn")]
)
def test_accents_match_however_they_are_stored(world, words, plain):
    composed, separate = (unicodedata.normalize(form, words) for form in ("NFC", "NFD"))
    filler = "filler " * 100
    for i, form in enumerate([composed, separate]):
        world.index(f"title{i}.md", "nothing", title=form)
        world.index(f"text{i}.md", f"{filler}{form.upper()} {filler}", title=f"text {i}")
    for query in (composed, separate, plain):
        snippets = {r.title: r.snippet for r in world.search("ana", query)}
        assert set(snippets) == {composed, separate, "text 0", "text 1"}
        assert snippets["text 0"].index(composed.upper()) == SNIPPET // 2
        assert snippets["text 1"].index(separate.upper()) == SNIPPET // 2
