"""Make OpenSearch match Postgres. The index is a copy that can be rebuilt at any time."""

import logging
import unicodedata
from uuid import UUID

import psycopg
from opensearchpy import OpenSearch
from opensearchpy.exceptions import OpenSearchException, RequestError, TransportError
from opensearchpy.helpers import scan, streaming_bulk

from kb.settings import Settings
from kb.storage.jobs import Job, enqueue

INDEX_LOCK = 0x6B62_6978  # advisory lock key: projections share it, a rebuild takes it alone
MAX_BATCH_BYTES = 2 * 1024 * 1024
# Generous, because OpenSearch can still carry out a write that we gave up on. If a purge has run
# by then, versions don't stop that write: the purged text is back in the index. Search's check
# against Postgres still hides it, and a rebuild removes it.
TIMEOUT = 120

# Raise this when a change to INDEX_BODY, or to what is written to the index, needs an index built
# afresh. The worker then rebuilds it at its next start. Indexes from before there were versions have
# none.
INDEX_VERSION = 6

AMOUNTS = ["thousands", "decimal_comma", "currency"]  # in this order
# Accents can be stored as separate characters, as in many macOS file names.
FOLDED = {
    "type": "custom",
    "char_filter": [*AMOUNTS, "accents"],
    "tokenizer": "standard",
    "filter": ["lowercase", "asciifolding"],
}
# Every form of a word becomes its base form: `umowie` and `umowy` match `umowa`. The Polish dictionary
# comes first, because it knows words by their composed accents (NFC), and names by their capital. It
# also changes some English words, such as `party` to `part`, but the same way in texts and queries.
# kstem does the English forms, and `plural` the many plurals that it leaves alone.
FORMS = {
    "type": "custom",
    "char_filter": AMOUNTS,
    "tokenizer": "standard",
    "filter": ["polish", "lowercase", "kstem", "plural", "asciifolding", "once"],
}
FORMS_FIELD = {"type": "text", "analyzer": "forms", "search_analyzer": "forms_query"}

INDEX_BODY = {
    "settings": {
        "number_of_shards": 1,
        "number_of_replicas": 0,
        "analysis": {
            "char_filter": {
                # Amounts, which have exactly two decimals, are indexed as 1234.56 in any notation.
                # `2 180,00` can also be a quantity and a price, so what was written stays as well.
                "thousands": {
                    "type": "pattern_replace",
                    "pattern": "(?<!\\d)(?<!\\d[.,])(\\d{1,3})([ ,\\u00a0\\u2009\\u202f])(\\d{3})"
                    "(?:\\2(\\d{3}))?[.,](\\d{2})(?![.,]?\\d)",
                    "replacement": "$1$3$4.$5 $0",
                },
                "decimal_comma": {
                    "type": "pattern_replace",
                    "pattern": "(?<!\\d)(?<!\\d[.,])(\\d+),(\\d{2})(?![.,]?\\d)",
                    "replacement": "$1.$2",
                },
                # A space between an amount and letters, as in `298.08zł`. Signs need none.
                "currency": {
                    "type": "pattern_replace",
                    "pattern": "(?<=(?<!\\d)(?<!\\d[.,])\\d{1,12}\\.\\d{2})(?=\\p{L})"
                    "|(?<=\\p{L})(?=\\d{1,12}\\.\\d{2}(?![.,]?\\d))",
                    "replacement": " ",
                },
                "accents": {
                    "type": "pattern_replace",
                    "pattern": "[\\u0300-\\u036f]",
                    "replacement": "",
                },
            },
            "analyzer": {
                "folded": FOLDED,
                "folded_query": FOLDED | {"filter": [*FOLDED["filter"], "most"]},
                "forms": FORMS,
                "forms_query": FORMS | {"filter": [*FORMS["filter"], "most"]},
            },
            "filter": {
                "polish": {"type": "hunspell", "locale": "pl_PL", "dedup": True},
                "plural": {"type": "stemmer", "language": "minimal_english"},
                # A word can have several base forms, which can be the same without accents.
                "once": {"type": "unique", "only_on_same_position": True},
                # OpenSearch refuses a query with over 1,024 pairs of a word and a field. Each word
                # is looked up in two fields by each of the two analyzers.
                "most": {"type": "limit", "max_token_count": 200},
            },
            "normalizer": {
                "folded": {
                    "type": "custom",
                    "char_filter": ["accents"],
                    "filter": ["lowercase", "asciifolding"],
                }
            },
        },
    },
    "mappings": {
        "_meta": {"version": INDEX_VERSION},
        "dynamic": "strict",
        "properties": {
            "document_id": {"type": "keyword"},
            "ordinal": {"type": "integer"},
            "doc_version": {"type": "long"},
            "access": {"type": "keyword"},
            "title": {
                "type": "text",
                "analyzer": "folded",
                "search_analyzer": "folded_query",
                "fields": {
                    "forms": FORMS_FIELD,
                    "sort": {"type": "keyword", "normalizer": "folded"},
                },
            },
            "text": {
                "type": "text",
                "analyzer": "folded",
                "search_analyzer": "folded_query",
                "fields": {"forms": FORMS_FIELD},
            },
        },
    },
}


class ProjectionError(Exception):
    """OpenSearch didn't do all of the work. The message never contains document content."""


class IndexRefused(Exception):
    """OpenSearch can't create our index. The message is for the person running the command."""


def connect_opensearch(settings: Settings) -> OpenSearch:
    """A client for the commands and the worker. The caller closes it."""
    return OpenSearch(hosts=[settings.opensearch_url], max_retries=0)


def quiet_opensearch_logs() -> None:
    """Keep documents and queries out of the logs.

    The library logs whole requests at DEBUG and INFO, and its WARNING records carry exception text
    that can quote a query, so only ERROR is allowed.
    """
    for name in ("opensearch", "opensearchpy"):  # its loggers have both names
        logging.getLogger(name).setLevel(logging.ERROR)


def create_index(os_client: OpenSearch, name: str) -> None:
    """Create the index unless it exists. Safe when several processes start at once."""
    try:
        os_client.indices.create(index=name, body=INDEX_BODY, request_timeout=TIMEOUT)
    except RequestError as e:
        if e.error != "resource_already_exists_exception":
            raise


def index_is_current(os_client: OpenSearch, name: str) -> bool:
    """Whether the index exists and was built by this version of the code."""
    found = os_client.indices.get_mapping(
        index=name, ignore_unavailable=True, request_timeout=TIMEOUT
    )
    mappings = found.get(name, {}).get("mappings", {})
    return mappings.get("_meta", {}).get("version") == INDEX_VERSION


def project(conn: psycopg.Connection, os_client: OpenSearch, index: str, job: Job) -> None:
    """Make the index match the current state of the job's document, or raise.

    Running it again repairs a partial failure. The job itself is left for the caller to finish
    or retry. The caller provides a connection that is not inside a `conn.transaction()` block:
    any open transaction is committed first, and the work is committed before returning.
    """
    conn.commit()  # otherwise the block below would only be a savepoint and keep its locks
    try:
        with conn.transaction():
            conn.execute("select pg_advisory_xact_lock_shared(%s)", (INDEX_LOCK,))
            _project(conn, os_client, index, job.document_id)
    except OpenSearchException as e:
        # The original message can quote document content.
        status = e.status_code if isinstance(e, TransportError) else ""
        raise ProjectionError(f"{job.document_id}: {type(e).__name__} {status}") from None


def _project(conn: psycopg.Connection, os_client: OpenSearch, index: str, doc: UUID) -> None:
    # Writing to a missing index would create it without our mapping.
    if not os_client.indices.exists(index=index):
        raise ProjectionError(f"index {index} does not exist")
    row = conn.execute(
        "select state, version, title, access from documents where id = %s for update", (doc,)
    ).fetchone()
    outdated: list[dict] = [{"term": {"document_id": str(doc)}}]
    if row and row["state"] == "indexed":
        _write_chunks(conn, os_client, index, doc, row)
        outdated.append({"range": {"doc_version": {"lt": row["version"]}}})
    # The delete only finds chunks that are visible to search, so make earlier writes visible.
    _refresh(os_client, index)
    result = os_client.delete_by_query(
        index=index,
        body={"query": {"bool": {"filter": outdated}}},
        refresh=True,  # deleted text stays searchable until the next refresh
        request_timeout=TIMEOUT,
    )
    if result["failures"] or result["version_conflicts"] or result["timed_out"]:
        raise ProjectionError(f"{doc}: old chunks were not all deleted")


def _write_chunks(
    conn: psycopg.Connection, os_client: OpenSearch, index: str, doc: UUID, row: dict
) -> None:
    chunks = conn.execute(
        "select ordinal, text from chunks where document_id = %s order by ordinal", (doc,)
    )
    actions = (
        {
            "_index": index,
            "_id": f"{doc}:{chunk['ordinal']}",
            "_version": row["version"],
            "_version_type": "external_gte",
            "_source": {
                "document_id": str(doc),
                "ordinal": chunk["ordinal"],
                "doc_version": row["version"],
                "access": row["access"],
                "title": unicodedata.normalize("NFC", row["title"]),
                "text": unicodedata.normalize("NFC", chunk["text"]),
            },
        }
        for chunk in chunks
    )
    results = streaming_bulk(
        os_client,
        actions,
        max_chunk_bytes=MAX_BATCH_BYTES,
        raise_on_error=False,  # its error would carry the document's text
        request_timeout=TIMEOUT,
    )
    for ok, item in results:
        if not ok:
            error = item["index"]["error"]["type"]
            raise ProjectionError(f"{item['index']['_id']}: {error}")


def _refresh(os_client: OpenSearch, index: str) -> None:
    result = os_client.indices.refresh(index=index, request_timeout=TIMEOUT)
    if result["_shards"]["failed"]:
        raise ProjectionError(f"index {index} could not be refreshed")


def rebuild(conn: psycopg.Connection, os_client: OpenSearch, index: str) -> int:
    """Replace the index with an empty one and queue every document; returns how many.

    Search finds nothing until the jobs have run. If this fails, run it again. The old index stays
    if OpenSearch refuses the new one (IndexRefused). As with `project`, any open transaction is
    committed first and `conn.transaction()` blocks are refused.
    """
    conn.commit()
    with conn.transaction():
        # Wait for running projections, whose write could recreate the index without our mapping.
        conn.execute("select pg_advisory_xact_lock(%s)", (INDEX_LOCK,))
        _check_index_body(os_client, index)
        os_client.indices.delete(index=index, ignore_unavailable=True, request_timeout=TIMEOUT)
        create_index(os_client, index)
        # Documents are locked before jobs, as everywhere, so that this can't deadlock.
        rows = conn.execute("select id from documents order by id for key share").fetchall()
        enqueue(conn, "project", *[row["id"] for row in rows])
    return len(rows)


def _check_index_body(os_client: OpenSearch, name: str) -> None:
    """Raise IndexRefused if OpenSearch couldn't create our index. Nothing is created or changed."""
    template = {"index_patterns": [name], "template": INDEX_BODY}
    try:
        os_client.indices.simulate_template(body=template, request_timeout=TIMEOUT)
    except TransportError as e:
        if not isinstance(e.status_code, int):  # no answer, so nothing was refused
            raise
        raise IndexRefused(
            "OpenSearch can't build the new search index, probably because it lacks the Polish"
            " dictionary. The old index was not changed. Run `docker compose up -d --wait`, then"
            " try again."
        ) from None


def index_contents(os_client: OpenSearch, index: str) -> set[tuple[str, int, str, tuple[str, ...]]]:
    """Every chunk in the index as (document ID, ordinal, text, sorted access), for tests."""
    _refresh(os_client, index)
    sources = (hit["_source"] for hit in scan(os_client, index=index))
    return {
        (s["document_id"], s["ordinal"], s["text"], tuple(sorted(s["access"]))) for s in sources
    }
