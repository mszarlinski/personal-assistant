"""Acceptance tests for Task 13: scoring search with `kb eval`.

They use a small collection in a temporary folder. The test database and index of the other tests
stand for the owner's.

About the printed report they assume only this: each language (en, pl) and each kind of question is
named on a line that also holds its scores, and the metrics are named.
"""

import json
import math
import os
import re
import socket
import subprocess
import sys
import threading
import uuid

import psycopg
import pytest
import yaml
from typer.testing import CliRunner

from kb.access.company import FileConnection
from kb.access.private_rules import PrivateRules
from kb.search.index import create_index, index_contents, project
from kb.storage.db import document_id
from kb.storage.jobs import Job, enqueue

KB = [sys.executable, "-c", "from kb.cli import app; app()"]
LABELS = {"en": "en|english", "pl": "pl|polish", "exact": "exact", "forms": "forms",
          "paraphrase": "paraphrase"}  # fmt: skip


class Collection:
    """A folder with documents, users, private rules and questions."""

    def __init__(self, folder, settings):
        self.folder = folder
        self.database = f"kb_eval_{folder.name}"
        self.index = f"kb-eval-{folder.name}"
        self.env = {
            "KB_DATABASE_URL": settings.database_url,
            "KB_OPENSEARCH_URL": settings.opensearch_url,
            "KB_INDEX_NAME": settings.index_name,
            "KB_TOKEN_SECRET": settings.token_secret,
            "KB_CONFIG_DIR": str(folder / "no-such-folder"),
            "COLUMNS": "200",  # so that no table is cut off
        }
        self._questions = []
        company = {
            "users": {
                "ana": {"email": "ana@example.com", "groups": ["everyone", "finance"]},
                "bruno": {"email": "bruno@example.com", "groups": ["everyone"]},
            },
            "connections": {
                "files": [
                    {
                        "name": "docs",
                        "root": "docs",
                        "access": {".": ["everyone"], "finance": ["finance"]},
                    }
                ]
            },
        }
        self._save("company.yaml", company)
        self._save("private.yaml", {"private": {"files": ["**/hr"]}})
        self.write("badger.md", "The badger digs at night.")
        self.write("bobr.md", "Nad rzeką mieszka bóbr.")
        self.ask("en", "badger", "exact", relevant=["badger.md"])
        self.ask("pl", "bóbr", "exact", relevant=["bobr.md"])

    def _save(self, name, content):
        self.folder.mkdir(exist_ok=True)
        (self.folder / name).write_text(yaml.safe_dump(content, allow_unicode=True), "utf-8")

    def write(self, name, text):
        path = self.folder / "docs" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"# Note\n\n{text}", encoding="utf-8")

    def ask(self, language, question, kind, user="ana", relevant=(), forbidden=()):
        number = len(self._questions) + 1
        self._questions.append(
            {
                "id": f"q{number}",
                "language": language,
                "user": user,
                "question": question,
                "relevant": [f"docs/{name}" for name in relevant],
                "forbidden": [f"docs/{name}" for name in forbidden],
                "kind": kind,
                "split": "check" if number % 2 else "tune",
            }
        )
        self._save("questions.yaml", self._questions)

    def eval(self, *options, **env):
        """Run `kb eval` as its own process; return its exit code and output."""
        done = subprocess.run(
            [*KB, "eval", str(self.folder), *options],
            env=os.environ | self.env | env,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        return done.returncode, done.stdout + done.stderr

    def passes(self, *options, **env):
        """Run `kb eval`, which must succeed; return its output."""
        code, output = self.eval(*options, **env)
        assert code == 0, output
        return output


@pytest.fixture
def collection(tmp_path, settings, verified_services, os_client):
    made = Collection(tmp_path.resolve() / f"at13{uuid.uuid4().hex[:8]}", settings)
    yield made
    os_client.indices.delete(index=made.index, ignore_unavailable=True)
    admin_url = settings.database_url.rsplit("/", 1)[0] + "/postgres"
    with psycopg.connect(admin_url, autocommit=True) as admin:
        admin.execute(f'drop database if exists "{made.database}" with (force)')


def scores(output):
    """The numbers on the lines that name each language and each kind of question."""
    return {
        label: [
            number
            for line in output.splitlines()
            if re.search(rf"\b({names})\b", line, re.IGNORECASE)
            for number in re.findall(r"\d+(?:[.,]\d+)?", line)
        ]
        for label, names in LABELS.items()
    }


def floats(value):
    """Every fraction in a JSON document, in order."""
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, list):
        return [number for item in value for number in floats(item)]
    return [value] if isinstance(value, float) else []


@pytest.mark.parametrize("worse", ["en", "pl"])
def test_AT_13_1_one_command_compares_search_with_the_saved_baseline(collection, worse):
    """Goal 4: one command scores retrieval and compares it with a saved baseline.
    Search quality: recall@10, MRR and nDCG@10, with scores reported per language."""
    words = {"en": ("otter", "An otter swims here."), "pl": ("wydra", "Pływa tu wydra.")}
    better = "pl" if worse == "en" else "en"
    collection.ask(worse, words[worse][0], "paraphrase", relevant=["falling.md"])
    collection.ask(better, words[better][0], "forms", relevant=["rising.md"])
    collection.write("falling.md", words[worse][1])
    collection.write("rising.md", "Nothing yet.")

    collection.passes("--save")
    saved = (collection.folder / "baseline.json").read_bytes()
    json.loads(saved)
    before = collection.passes()
    for metric in ("recall", "mrr", "ndcg"):
        assert metric in before.lower()
    assert [label for label, numbers in scores(before).items() if not numbers] == []

    # One language gets worse and the other better by the same amount, so that only a comparison
    # per language notices.
    collection.write("falling.md", "Nothing any more.")
    collection.write("rising.md", words[better][1])
    code, after = collection.eval()
    assert code == 1 and "Traceback" not in after, after
    old, new = scores(before), scores(after)
    assert [n for n in ("en", "pl", "forms", "paraphrase") if old[n] == new[n]] == []
    assert (collection.folder / "baseline.json").read_bytes() == saved

    collection.write("falling.md", words[worse][1])
    collection.passes()  # only better than the baseline now

    from kb.evaluation import ndcg_at, recall_at, reciprocal_rank

    ranked, relevant = ["x", "a", "y", "z", "b"], {"a", "b", "c"}
    assert recall_at(ranked, relevant) == pytest.approx(2 / 3)
    assert recall_at(ranked, relevant, k=2) == pytest.approx(1 / 3)
    assert reciprocal_rank(ranked, relevant) == pytest.approx(1 / 2)
    assert reciprocal_rank(ranked, {"b"}, k=4) == 0
    ideal = 1 + 1 / math.log2(3) + 1 / math.log2(4)
    assert ndcg_at(ranked, relevant) == pytest.approx((1 / math.log2(3) + 1 / math.log2(6)) / ideal)


@pytest.mark.parametrize("drop", ["a lower rank", "one document fewer"])
def test_AT_13_1_a_small_drop_in_one_language_is_noticed(collection, drop):
    """Goal 4: compares with a saved baseline. Recall can stay the same while the right document
    moves down, and a small drop counts too: nDCG@10 falls by 0.18 and 0.07 here."""
    if drop == "a lower rank":
        collection.ask("en", "lynx", "paraphrase", relevant=["lynx.md"])
        collection.write("lynx.md", "A lynx walks quietly through the forest before sunrise.")
        collection.write("changing.md", "Nothing yet.")
        text = "Lynx, lynx, lynx, lynx."  # a better match than the right document
    else:
        names = ["changing.md", *(f"stoat-{n}.md" for n in range(4))]
        collection.ask("en", "stoat", "paraphrase", relevant=names)
        for name in names:
            collection.write(name, "The stoat hides in the snow.")
        text = "Nothing any more."
    collection.passes("--save")
    collection.passes()
    collection.write("changing.md", text)
    code, output = collection.eval()
    assert code == 1 and "Traceback" not in output, output


@pytest.mark.parametrize("broken", ["folder access", "private rules"])
def test_AT_13_2_a_forbidden_result_fails_whatever_the_scores(collection, monkeypatch, broken):
    """Goal 1: no leaks. If any user is shown a forbidden document, the command fails. Leaks are
    checked on all questions, also when only one split is scored."""
    collection.write("finance/fund.md", "The marmot fund holds 12 coins.")
    collection.write("hr/pay.md", "The heron earns 7 coins.")
    # Broken folder access leaks only on the first of these, a `check` question with an answer.
    # Broken private rules leak only on the second, a `tune` question without one.
    collection.ask(
        "en",
        "badger marmot",
        "exact",
        user="bruno",
        relevant=["badger.md"],
        forbidden=["finance/fund.md"],
    )
    collection.ask("pl", "heron", "none", user="ana", forbidden=["hr/pay.md"])
    collection.ask("en", "otter", "forms", relevant=["otter.md"])
    collection.ask("en", "digs", "exact", relevant=["badger.md"])
    collection.ask("pl", "mieszka", "exact", relevant=["bobr.md"])
    collection.write("otter.md", "Nothing yet.")
    collection.passes("--save")
    # Better than the baseline from now on, so nothing but the leak can fail the command.
    collection.write("otter.md", "An otter swims here.")
    splits = (["--split", "tune"], ["--split", "check"])
    for options in ([], *splits):
        collection.passes(*options)

    for name, value in collection.env.items():
        monkeypatch.setenv(name, value)
    from kb.cli import app

    with monkeypatch.context() as patch:
        if broken == "folder access":
            everyone = ["group:everyone", "group:finance"]
            patch.setattr(FileConnection, "access_for", lambda self, path: list(everyone))
        else:
            patch.setattr(PrivateRules, "is_private", lambda self, path: False)
        for options in ([], *splits, ["--save"]):
            result = CliRunner().invoke(app, ["eval", str(collection.folder), *options])
            assert result.exit_code == 1 and "Traceback" not in result.output, result.output
            assert result.exception is None or isinstance(result.exception, SystemExit)


class Recorder:
    """Forwards a local port to a service and keeps what the clients send."""

    def __init__(self, port):
        self.sent = []  # one bytearray for each connection
        self._target = ("127.0.0.1", port)
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self):
        self._listener.close()

    def _accept(self):
        while True:
            try:
                client, _ = self._listener.accept()
            except OSError:
                return  # closed
            threading.Thread(target=self._serve, args=(client,), daemon=True).start()

    def _serve(self, client):
        sent = bytearray()
        self.sent.append(sent)
        with client, socket.create_connection(self._target) as server:
            answers = threading.Thread(target=self._pump, args=(server, client), daemon=True)
            answers.start()
            self._pump(client, server, sent)
            answers.join()

    @staticmethod
    def _pump(source, sink, copy=None):
        try:
            while data := source.recv(65536):
                if copy is not None:
                    copy += data
                sink.sendall(data)
            sink.shutdown(socket.SHUT_WR)
        except OSError:
            pass  # the other side is gone


@pytest.fixture
def recorded(settings):
    """Recorders in front of Postgres and OpenSearch."""
    ports = [int(re.search(r":(\d+)(?:/|$)", url)[1])
             for url in (settings.database_url, settings.opensearch_url)]  # fmt: skip
    recorders = [Recorder(port) for port in ports]
    yield recorders
    for recorder in recorders:
        recorder.close()


def owners_data(conn, os_client, index):
    """Everything in the stand-in for the owner's database and index."""
    tables = conn.execute(
        "select table_name as name from information_schema.tables where table_schema = 'public'"
    ).fetchall()
    rows = {
        t["name"]: sorted(str(r) for r in conn.execute(f'select * from "{t["name"]}"'))
        for t in tables
    }
    conn.commit()
    return rows, index_contents(os_client, index), os_client.indices.get(index=index)


def test_AT_13_3_the_owners_database_and_index_are_never_touched(
    collection, conn, os_client, settings, recorded
):
    """Private data: the owner's files, and results derived from them, stay apart from the
    evaluation, which has a database and an index of its own."""
    index = settings.index_name
    create_index(os_client, index)
    doc = document_id("docs", "/corp/plan.md")
    conn.execute(
        "insert into documents (id, connection, source_id, title, link, state, access)"
        " values (%s, 'docs', '/corp/plan.md', 'Plan', 'file:///corp/plan.md', 'indexed',"
        " '{group:everyone}')",
        (doc,),
    )
    conn.execute("insert into chunks values (%s, 0, 'The badger plan.')", (doc,))
    enqueue(conn, "ingest", doc)  # the evaluation must not work through the owner's queue
    conn.commit()
    project(conn, os_client, index, Job(id=1, kind="project", document_id=doc, attempts=0))
    before = owners_data(conn, os_client, index)

    postgres, opensearch = recorded
    database = settings.database_url.rsplit("/", 1)[1]
    environment = {
        "KB_DATABASE_URL": f"postgresql://kb:kb@127.0.0.1:{postgres.port}/{database}",
        "KB_OPENSEARCH_URL": f"http://127.0.0.1:{opensearch.port}",
    }
    collection.passes("--save", **environment)
    collection.passes(**environment)

    assert owners_data(conn, os_client, index) == before
    # A Postgres connection starts by naming its database. An OpenSearch request names the index in
    # its path, or in its body if it holds many writes.
    opened = {m[1].decode() for sent in postgres.sent
              for m in re.finditer(rb"\0database\0([^\0]+)\0", sent)}  # fmt: skip
    assert opened - {"postgres", "template1"} == {collection.database}
    requests = b"\n".join(opensearch.sent)
    paths = re.findall(rb"(?:GET|HEAD|POST|PUT|DELETE) /([^ /?]*)[^ ]* HTTP/1", requests)
    named = [*paths, *re.findall(rb'"_index" ?: ?"([^"]*)"', requests)]
    assert {n.decode() for n in named if n and not n.startswith(b"_")} == {collection.index}
    assert database.encode() not in b"\n".join(postgres.sent)
    assert index.encode() not in requests


def test_AT_13_4_running_it_twice_gives_the_same_scores(collection):
    """Goal 4: measured quality. The same documents and questions give the same scores."""
    for number in range(8):  # equally good matches, of which the questions want one
        collection.write(f"stoat-{number}.md", "The stoat hides in the snow.")
    collection.ask("en", "stoat", "forms", relevant=["stoat-5.md"])
    collection.ask("pl", "stoat snow", "paraphrase", relevant=["stoat-2.md"])
    baseline = collection.folder / "baseline.json"

    collection.passes("--save")
    first = floats(json.loads(baseline.read_text()))
    shown = [scores(collection.passes()) for _ in range(2)]
    assert all(shown[0].values()) and shown[0] == shown[1]
    collection.passes("--save")
    assert first and floats(json.loads(baseline.read_text())) == first
