"""Keyword search. OpenSearch suggests documents; Postgres decides which of them are returned."""

import re
import unicodedata
from dataclasses import dataclass
from itertools import chain

import psycopg
from opensearchpy import OpenSearch
from opensearchpy.exceptions import OpenSearchException

from kb.access.apply import load_private
from kb.access.paths import ConfigError

MAX_QUERY = 500
MAX_LIMIT = 50
PAGE_SIZE = 50
MAX_PAGES = 10
SNIPPET = 240
EXACT_BOOST = 1.5  # how much more a word counts as typed than in another form

_WORD = re.compile(r"[\w\u0300-\u036f]+")  # the range holds accents stored as separate characters
# Letters that the index's asciifolding filter replaces but Unicode doesn't decompose.
_LETTERS = {
    "ł": "l", "đ": "d", "ð": "d", "ø": "o", "ħ": "h", "ŧ": "t", "ı": "i", "ŋ": "n",
    "æ": "ae", "œ": "oe", "ß": "ss", "þ": "th",
}  # fmt: skip


class UnknownUser(Exception):
    """The user isn't in the company config."""


class InvalidQuery(Exception):
    """The query or limit can't be used. The message never contains the query."""


@dataclass(frozen=True)
class Result:
    document_id: str
    title: str
    link: str
    snippet: str
    connection: str


def search(
    conn: psycopg.Connection,
    os_client: OpenSearch,
    index: str,
    user_id: str,
    query: str,
    limit: int = 10,
) -> list[Result]:
    """The best matches that the user may see now, however old the index is.

    The caller provides a connection from `kb.storage.db.connect` that is not inside a
    `conn.transaction()` block (psycopg refuses that). Any open transaction is committed first,
    because its older snapshot could hide a revocation.

    Errors from Postgres and OpenSearch reach the caller, and no results are returned then. Their
    messages can quote the query, so don't log them.
    """
    query = _clean(query, limit)
    conn.commit()
    with conn.transaction():
        principals = _principals(conn, user_id)

    seen: set[str] = set()
    confirmed: dict[str, dict] = {}  # document ID -> Postgres row, best match first
    for page in range(MAX_PAGES):
        hits = _candidates(os_client, index, query, principals, page)
        seen.update(doc for doc, _ in hits)
        # Earlier results are checked again, so that one snapshot covers everything returned. The
        # keys keep a document single if it is on two pages because the index changed in between.
        earlier = {doc: row["ordinal"] for doc, row in confirmed.items()}
        confirmed = _confirm(conn, user_id, earlier | dict(hits))
        if len(confirmed) >= limit or len(hits) < PAGE_SIZE:
            break

    results = [
        Result(doc, row["title"], row["link"], _snippet(row["text"], query), row["connection"])
        for doc, row in list(confirmed.items())[:limit]
    ]
    with conn.transaction():
        conn.execute(
            "insert into audit (user_id, query, returned, dropped) values (%s, %s, %s::uuid[], %s)",
            (user_id, query, [r.document_id for r in results], len(seen) - len(confirmed)),
        )
    return results


def _clean(query: str, limit: int) -> str:
    query = unicodedata.normalize("NFC", query).strip()  # as in the index
    if not query:
        raise InvalidQuery("the query is empty")
    if len(query) > MAX_QUERY:
        raise InvalidQuery(f"the query is longer than {MAX_QUERY} characters")
    # Postgres can store neither, so the search couldn't be audited.
    if any(c == "\0" or "\ud800" <= c <= "\udfff" for c in query):
        raise InvalidQuery("the query contains an invalid character")
    if not 1 <= limit <= MAX_LIMIT:
        raise InvalidQuery(f"the limit must be between 1 and {MAX_LIMIT}")
    return query


def _principals(conn: psycopg.Connection, user_id: str) -> list[str]:
    rows = conn.execute(
        "select group_id from users left join memberships on user_id = id where id = %s",
        (user_id,),
    ).fetchall()
    if not rows:
        raise UnknownUser("unknown user")
    groups = [r["group_id"] for r in rows if r["group_id"] is not None]
    return [f"user:{user_id}", *(f"group:{g}" for g in groups)]


def _candidates(
    os_client: OpenSearch, index: str, query: str, principals: list[str], page: int
) -> list[tuple[str, int]]:
    """One page of (document ID, ordinal of its best chunk), best match first."""
    # The score uses word counts from the whole index, so the order of results can hint that hidden
    # documents use a word. This is an accepted limit, described in the design.
    matches = {
        "query": query,
        "type": "cross_fields",  # share word counts, so a word common in titles still counts there
    }
    exact = {"fields": ["title^2", "text"], "boost": EXACT_BOOST}
    forms = {"fields": ["title.forms^2", "text.forms"]}
    body = {
        "query": {
            "bool": {
                "should": [{"multi_match": matches | exact}, {"multi_match": matches | forms}],
                "minimum_should_match": 1,
                "filter": {"terms": {"access": principals}},
            }
        },
        "collapse": {"field": "document_id"},
        # Equal scores need a fixed order for paging. The ID comes last, because it depends on where
        # the files are, so scores of `kb eval` would differ between folders.
        "sort": ["_score", "title.sort", "document_id"],
        "from": page * PAGE_SIZE,
        "size": PAGE_SIZE,
        "_source": ["document_id", "ordinal"],
    }
    response = os_client.search(index=index, body=body)
    if response["timed_out"] or response["_shards"]["failed"]:
        raise OpenSearchException("the search response is incomplete")
    sources = [hit["_source"] for hit in response["hits"]["hits"]]
    return [(s["document_id"], s["ordinal"]) for s in sources]


def _confirm(conn: psycopg.Connection, user_id: str, candidates: dict[str, int]) -> dict[str, dict]:
    """The candidates that the user may see, in the same order, read in one fresh snapshot."""
    with conn.transaction():
        conn.execute("set transaction isolation level repeatable read, read only")
        principals = _principals(conn, user_id)
        try:
            private = load_private(conn)
        except ConfigError:
            # The original message quotes a private path.
            raise ConfigError("the stored private rules are unreadable") from None
        if private is None:  # no rules were ever applied, so nothing is known to be shareable
            return {}
        rules, _ = private
        rows = conn.execute(
            "select d.id, d.title, d.link, d.connection, d.source_id, c.ordinal, c.text"
            " from unnest(%s::uuid[], %s::int[]) as hit (id, ordinal)"
            " join documents d on d.id = hit.id"
            " join chunks c on c.document_id = d.id and c.ordinal = hit.ordinal"
            " where d.state = 'indexed' and d.access && %s::text[] and d.source_id is not null",
            (list(candidates), list(candidates.values()), principals),
        ).fetchall()
    allowed = {str(r["id"]): r for r in rows if not rules.is_private(r["source_id"])}
    return {doc: allowed[doc] for doc in candidates if doc in allowed}


def _snippet(text: str, query: str) -> str:
    """The part of the text around the first query word that occurs in it, or else around the first
    that begins like a word in it, which is probably another form. Without either, its start."""
    positions: dict[str, int] = {}
    for match in _WORD.finditer(text):
        positions.setdefault(_fold(match[0]), match.start())
    words = [_fold(word) for word in _WORD.findall(query)]
    exact = (positions[w] for w in words if w in positions)
    beginnings = [w[: max(4, len(w) - 3)] for w in words if len(w) >= 4]
    similar = (at for b in beginnings for word, at in positions.items() if word.startswith(b))
    found = next(chain(exact, similar), 0)
    start = max(0, min(found - SNIPPET // 2, len(text) - SNIPPET))
    return text[start : start + SNIPPET]


def _fold(word: str) -> str:
    """Drop case and accents as the index's analyzer does: 'Łódź' becomes 'lodz'."""
    folded = ""
    for char in word:
        if "\u0300" <= char <= "\u036f":
            continue
        plain = _LETTERS.get(char.lower())
        if plain is None:
            decomposed = unicodedata.normalize("NFKD", char)
            plain = "".join(c for c in decomposed if not unicodedata.combining(c))
        folded += plain.lower() if plain and plain.isascii() else char.lower()
    return folded
