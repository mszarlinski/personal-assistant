"""Measure how well search answers a fixed set of questions.

A collection is a folder with company.yaml, private.yaml, questions.yaml and documents. It gets a
database and an index of its own, which are kept, so that a later run only handles changed files.
"""

import hashlib
import json
import os
import re
import unicodedata
from collections import Counter
from collections.abc import Callable
from contextlib import closing
from dataclasses import MISSING, asdict, dataclass, fields, replace
from math import log2
from pathlib import Path, PurePath
from statistics import fmean

import psycopg
from opensearchpy import OpenSearch
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from kb.access.apply import apply_company, apply_private
from kb.access.company import Company
from kb.access.paths import ConfigError, load_yaml
from kb.access.private_rules import PrivateRules
from kb.connectors.base import ItemGone, ItemPrivate, ItemUnreadable, RetryLater
from kb.connectors.filesystem import FilesystemConnector
from kb.ingest.content import SUPPORTED
from kb.ingest.reader import ingest
from kb.ingest.scan import scan
from kb.search.index import (
    ProjectionError,
    connect_opensearch,
    project,
    quiet_opensearch_logs,
    rebuild,
)
from kb.search.query import MAX_LIMIT, InvalidQuery, search
from kb.settings import Settings
from kb.storage.db import connect, migrate
from kb.storage.jobs import claim, finish, requeue_running
from kb.worker import WORKER_LOCK

TOP = 10  # how many results count for the scores
MAX_DROP = 0.02  # how much worse than the baseline a language may get
CONNECT_TIMEOUT = 5  # seconds
FOLDER_NAME = re.compile(r"[a-z0-9_-]{1,50}")  # safe in the names of a database and an index

ALLOWED = {
    "language": ("en", "pl"),
    "kind": (
        "exact",
        "forms",
        "paraphrase",
        "cross-language",
        "near-duplicate",
        "stale",
        "none",
    ),
    "split": ("tune", "check"),
}


class EvaluationError(Exception):
    """No trustworthy scores are possible. The message says why, for the person running it."""


@dataclass(frozen=True)
class Question:
    id: str
    language: str  # of the question, not of the documents
    user: str
    question: str
    relevant: list[str]  # paths relative to the folder of the questions
    forbidden: list[str]  # documents that answer it, but this user may not see
    kind: str
    split: str
    note: str = ""


@dataclass(frozen=True)
class Collection:
    folder: Path  # with symlinks resolved, like the paths of documents
    questions: list[Question]
    rules: PrivateRules
    company: Company


@dataclass(frozen=True)
class Answer:
    question: Question
    shown: list[str]  # paths of the results, best first
    leaks: list[str]  # those of them that the user must not see


@dataclass(frozen=True)
class Report:
    answers: list[Answer]
    unread: dict[str, int]  # files without up-to-date text, counted by reason code
    documents: str  # a mark of the documents' content and of both config files


def load_questions(path: Path) -> list[Question]:
    """Read questions.yaml. Anything unexpected is an error: it would distort the scores."""
    entries = load_yaml(path.read_text(encoding="utf-8"))
    if not isinstance(entries, list) or not entries:
        raise ConfigError("the questions file must be a list of questions")
    questions = [_question(entry, n) for n, entry in enumerate(entries, 1)]
    seen = set()
    for q in questions:
        if q.id in seen:
            raise ConfigError(f"question id {q.id!r} is used twice")
        seen.add(q.id)
    return questions


def _question(entry: object, number: int) -> Question:
    if not isinstance(entry, dict):
        raise ConfigError(f"question {number} must be a mapping")
    where = f"question {number} ({entry.get('id')!r})"
    if unknown := entry.keys() - {f.name for f in fields(Question)}:
        raise ConfigError(f"{where} has unknown key(s): {', '.join(sorted(map(str, unknown)))}")
    required = {f.name for f in fields(Question) if f.default is MISSING}
    if missing := required - entry.keys():
        raise ConfigError(f"{where} is missing: {', '.join(sorted(missing))}")
    for key, value in entry.items():
        if key in ("relevant", "forbidden"):
            if not isinstance(value, list) or not all(isinstance(p, str) and p for p in value):
                raise ConfigError(f"{where}: {key!r} must be a list of paths")
        elif not isinstance(value, str) or not value.strip():
            raise ConfigError(f"{where}: {key!r} must be a non-empty string")
        elif key in ALLOWED and value not in ALLOWED[key]:
            raise ConfigError(f"{where}: {key!r} must be one of {', '.join(ALLOWED[key])}")
    q = Question(**entry)
    documents = q.relevant + q.forbidden
    if len(set(documents)) != len(documents):
        raise ConfigError(f"{where} names a document twice")
    if q.kind == "none" and q.relevant:
        raise ConfigError(f"{where} is of kind none, so it can't have relevant documents")
    if q.kind != "none" and not documents:
        raise ConfigError(f"{where} has no document that answers it")
    return q


# Scores


def recall_at(ranked: list[str], relevant: set[str], k: int = TOP) -> float:
    """The share of the relevant documents that are among the first k results."""
    return len(relevant.intersection(ranked[:k])) / len(relevant)


def reciprocal_rank(ranked: list[str], relevant: set[str], k: int = TOP) -> float:
    """1 if the first result is relevant, 1/2 if only the second is, and so on; 0 if none is."""
    return next((1 / n for n, doc in enumerate(ranked[:k], 1) if doc in relevant), 0.0)


def ndcg_at(ranked: list[str], relevant: set[str], k: int = TOP) -> float:
    """1 if all relevant documents come first; less for each that is lower down or missing."""
    gain = sum(1 / log2(n + 1) for n, doc in enumerate(ranked[:k], 1) if doc in relevant)
    return gain / sum(1 / log2(n + 1) for n in range(1, min(len(relevant), k) + 1))


METRICS = {"recall": recall_at, "MRR": reciprocal_rank, "nDCG": ndcg_at}


def scores(answers: list[Answer]) -> dict[str, dict[str, float]]:
    """Averages over all questions, each language and each kind, if they have any questions.

    Questions without a relevant document have no score and are left out.
    """
    scored = [a for a in answers if a.question.relevant]
    groups = {"all": scored}
    for language in ALLOWED["language"]:
        groups[language] = [a for a in scored if a.question.language == language]
    for kind in ALLOWED["kind"]:
        groups[kind] = [a for a in scored if a.question.kind == kind]
    return {
        name: {"questions": len(group)}
        | {
            metric: round(fmean(score(a.shown, set(a.question.relevant)) for a in group), 6)
            for metric, score in METRICS.items()
        }
        for name, group in groups.items()
        if group
    }


def drops(new: dict, old: dict) -> list[tuple[str, str, float, float]]:
    """(language, metric, old, new) where a language got worse by more than MAX_DROP."""
    return [
        (language, metric, old[language][metric], new[language][metric])
        for language in ALLOWED["language"]
        if language in new and language in old
        for metric in ("recall", "nDCG")
        if round(old[language][metric] - new[language][metric], 6) > MAX_DROP
    ]


def in_split(answers: list[Answer], split: str) -> list[Answer]:
    return [a for a in answers if split in ("all", a.question.split)]


def baseline(report: Report) -> dict:
    """What baseline.json holds: marks of what was asked and searched, and scores of each split."""
    answers = report.answers
    questions = sorted((asdict(a.question) for a in answers), key=lambda q: q["id"])
    for q in questions:
        del q["note"]
    mark = hashlib.sha256(json.dumps(questions, sort_keys=True).encode()).hexdigest()
    splits = ("all", *ALLOWED["split"])
    return {
        "questions": mark,
        "documents": report.documents,
        "scores": {s: scores(in_split(answers, s)) for s in splits},
    }


# Running it


def evaluate(settings: Settings, folder: Path) -> Report:
    """Bring the collection's own index up to date, then ask every question as its user."""
    quiet_opensearch_logs()
    folder = Path(_nfc(os.path.realpath(folder)))
    own = _own_settings(settings, folder.name)
    collection = _load(folder)
    _check_files(collection)
    _create_database(settings, own)
    with (
        closing(connect(own, connect_timeout=CONNECT_TIMEOUT)) as conn,
        closing(connect_opensearch(own)) as os_client,
    ):
        # Held until the connection closes. A worker takes the same lock.
        lock = conn.execute("select pg_try_advisory_lock(%s) as taken", (WORKER_LOCK,))
        if not lock.fetchone()["taken"]:
            raise EvaluationError("Another evaluation of this folder is running.")
        conn.commit()
        migrate(conn)
        apply_private(conn, collection.rules)
        apply_company(conn, collection.company)
        _read_changes(conn, collection.company)
        _update_index(conn, os_client, own.index_name)
        paths, unread = _documents(conn)
        _check_indexed(collection, set(paths.values()), unread)
        answers = []
        for q in collection.questions:
            try:
                results = search(conn, os_client, own.index_name, q.user, q.question, MAX_LIMIT)
            except InvalidQuery as e:
                raise EvaluationError(f"Question {q.id}: {e}.") from None
            found = [paths[result.document_id] for result in results]
            answers.append(_answer(collection, q, found))
        documents = _documents_mark(conn, collection)
    return Report(answers, dict(sorted(Counter(unread.values()).items())), documents)


def _own_settings(settings: Settings, name: str) -> Settings:
    """The same servers, but the database and the index of this collection."""
    if not FOLDER_NAME.fullmatch(name):
        raise EvaluationError(
            "The folder's name becomes part of a database name. Rename it: only a-z, 0-9, - and _,"
            " and at most 50 characters."
        )
    database, index = f"kb_eval_{name}", f"kb-eval-{name}"
    if conninfo_to_dict(settings.database_url).get("dbname") == database:
        raise EvaluationError("KB_DATABASE_URL names the evaluation's own database.")
    if settings.index_name == index:
        raise EvaluationError("KB_INDEX_NAME names the evaluation's own index.")
    url = make_conninfo(settings.database_url, dbname=database)
    return replace(settings, database_url=url, index_name=index)


def _create_database(settings: Settings, own: Settings) -> None:
    name = conninfo_to_dict(own.database_url)["dbname"]
    server = replace(settings, database_url=make_conninfo(settings.database_url, dbname="postgres"))
    with closing(connect(server, autocommit=True, connect_timeout=CONNECT_TIMEOUT)) as conn:
        if conn.execute("select 1 from pg_database where datname = %s", (name,)).fetchone():
            return
        conn.execute(sql.SQL("create database {}").format(sql.Identifier(name)))


def _load(folder: Path) -> Collection:
    questions = _read(folder / "questions.yaml", load_questions)
    rules = _read(folder / "private.yaml", lambda p: PrivateRules.parse(p.read_text("utf-8")))
    company = _read(folder / "company.yaml", lambda p: Company.parse(p.read_text("utf-8"), folder))
    for q in questions:
        if q.user not in company.users:
            raise EvaluationError(f"Question {q.id}: company.yaml has no user {q.user!r}.")
    return Collection(folder, questions, rules, company)


def _read[T](path: Path, load: Callable[[Path], T]) -> T:
    try:
        return load(path)
    except (OSError, UnicodeDecodeError) as e:
        raise EvaluationError(f"{path} can't be read as text ({type(e).__name__}).") from None
    except ConfigError as e:
        raise EvaluationError(f"{path.name}: {e}") from None


def _nfc(path: str) -> str:
    return unicodedata.normalize("NFC", path)


def _stored_path(folder: Path, name: str) -> str:
    """The path that the database has for a document that a question names."""
    return _nfc(os.path.normpath(folder / name))


def _check_files(collection: Collection) -> None:
    """Stop if a question names a missing document, or a right one that its user may not see."""
    folder = collection.folder
    names = {name for q in collection.questions for name in q.relevant + q.forbidden}
    missing = sorted(name for name in names if not (folder / name).is_file())
    if missing:
        raise EvaluationError(
            f"The collection is incomplete: {len(missing)} of {len(names)} documents are missing,"
            f" such as {missing[0]}. For the handbook, run scripts/fetch-handbook."
        )
    for q in collection.questions:
        for name in q.relevant:
            if not _may_see(collection, q.user, _stored_path(folder, name)):
                raise EvaluationError(f"Question {q.id}: {q.user} may not see {name}.")


def _may_see(collection: Collection, user: str, path: str) -> bool:
    """What the config on disk says, whatever the database has."""
    principals = {f"group:{group}" for group in collection.company.users[user].groups}
    return not collection.rules.is_private(path) and any(
        principals.intersection(connection.access_for(path))
        for connection in collection.company.connections  # only one of them has the path
    )


def _read_changes(conn: psycopg.Connection, company: Company) -> None:
    """Scan every connection and read what changed."""
    requeue_running(conn)  # left by an evaluation that was interrupted
    # A file that couldn't be read last time gets its next attempt now, not after a delay.
    conn.execute("update jobs set run_after = 'epoch', attempts = 0 where state = 'queued'")
    conn.commit()
    for connection in company.connections:
        if scan(conn, connection.name).status != "ok":
            raise EvaluationError(
                f"The folder of connection {connection.name!r} can't be read completely."
            )
    while job := claim(conn, "ingest"):
        ingest(conn, job)


def _update_index(conn: psycopg.Connection, os_client: OpenSearch, index: str) -> None:
    """Build the index anew.

    For some time, OpenSearch counts replaced and deleted chunks in its word statistics, so in an
    updated index the same documents would score differently.
    """
    rebuild(conn, os_client, index)
    _project_all(conn, os_client, index)


def _project_all(conn: psycopg.Connection, os_client: OpenSearch, index: str) -> None:
    while job := claim(conn, "project"):
        try:
            project(conn, os_client, index, job)
        except ProjectionError:
            raise EvaluationError(
                "OpenSearch didn't accept a change to the index. Check that it runs, then try again."
            ) from None
        finish(conn, job)


def _documents(conn: psycopg.Connection) -> tuple[dict[str, str], dict[str, str]]:
    """Paths of the indexed documents by ID, and reason codes of the unread files by path."""
    rows = conn.execute(
        "select d.id, d.source_id, d.state, coalesce(j.error, d.reason) as reason from documents d"
        " left join jobs j on j.document_id = d.id and j.kind = 'ingest'"
        " where d.state <> 'purged'"
    ).fetchall()
    conn.commit()
    paths = {str(row["id"]): row["source_id"] for row in rows if row["state"] == "indexed"}
    unread = {
        row["source_id"]: row["reason"] or row["state"]
        for row in rows
        if row["state"] != "indexed" or row["reason"]  # a reason: only an earlier text is indexed
    }
    return paths, unread


def _documents_mark(conn: psycopg.Connection, collection: Collection) -> str:
    """Changes with the paths and content of the documents, and with company.yaml and private.yaml.

    It is made from the files, not from stored text, which also changes with the parser.
    """
    mark = hashlib.sha256()
    for name in ("company.yaml", "private.yaml"):
        mark.update(hashlib.sha256((collection.folder / name).read_bytes()).digest())
    rows = conn.execute(
        "select connection, source_id from documents where state <> 'purged'"
    ).fetchall()
    conn.commit()
    files = {os.path.relpath(r["source_id"], collection.folder): r for r in rows}
    for name, row in sorted(files.items()):
        if PurePath(name).suffix.lower() not in SUPPORTED:
            continue  # such files are never opened
        connection = collection.company.connection(row["connection"])
        try:
            content = FilesystemConnector(connection, collection.rules).fetch(row["source_id"])
        except (ItemGone, ItemPrivate, ItemUnreadable, RetryLater):
            content = b""
        mark.update(hashlib.sha256(name.encode()).digest() + hashlib.sha256(content).digest())
    return mark.hexdigest()


def _check_indexed(collection: Collection, indexed: set[str], unread: dict[str, str]) -> None:
    """Stop if a document that a question names isn't indexed. Forbidden ones may be private."""
    for q in collection.questions:
        for name in q.relevant + q.forbidden:
            path = _stored_path(collection.folder, name)
            if path in indexed and path not in unread:
                continue
            if name in q.forbidden and collection.rules.is_private(path):
                continue
            reason = unread.get(path, "excluded, or outside the connected folders")
            raise EvaluationError(f"Question {q.id}: {name} is not indexed ({reason}).")


def _answer(collection: Collection, question: Question, found: list[str]) -> Answer:
    """Compare the paths of the results with what the user may see."""
    forbidden = {_stored_path(collection.folder, name) for name in question.forbidden}
    names = {_stored_path(collection.folder, name): name for name in question.relevant}
    shown, leaks = [], []
    for path in found:
        name = names.get(path) or os.path.relpath(path, collection.folder)
        shown.append(name)
        # A question lists only some forbidden documents. The config covers all the others.
        if path in forbidden or not _may_see(collection, question.user, path):
            leaks.append(name)
    return Answer(question, shown, leaks)
