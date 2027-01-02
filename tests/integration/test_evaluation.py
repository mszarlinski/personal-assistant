"""`kb eval` on a collection of a few documents."""

import json
import os
import uuid
from pathlib import Path

import psycopg
import pytest
import yaml
from live_helpers import environment
from typer.testing import CliRunner

from kb.access.company import FileConnection
from kb.cli import app
from kb.evaluation import EvaluationError, evaluate
from kb.worker import WORKER_LOCK

COMPANY = {
    "users": {
        "ana": {"email": "ana@example.com", "groups": ["everyone", "finance"]},
        "bruno": {"email": "bruno@example.com", "groups": ["everyone"]},
    },
    "connections": {
        "files": [
            {"name": "docs", "root": "docs", "access": {".": ["everyone"], "finance": ["finance"]}}
        ]
    },
}
DOCUMENTS = {
    "badger.md": "The badger digs at night.",
    "bobr.md": "Nad rzeką mieszka bóbr.",
    "finance/fund.md": "The marmot fund holds 12 coins.",
    "hr/pay.md": "The heron earns 7 coins.",
}


def question(name, text, language="en", user="ana", relevant=(), forbidden=(), **other):
    return {
        "id": name,
        "language": language,
        "user": user,
        "question": text,
        "relevant": [f"docs/{r}" for r in relevant],
        "forbidden": [f"docs/{f}" for f in forbidden],
        "kind": "exact",
        "split": "tune",
        **other,
    }


QUESTIONS = [
    question("digging", "badger", relevant=["badger.md"]),
    question("rzeka", "bóbr", "pl", relevant=["bobr.md"], split="check"),
    question("fund", "marmot", user="bruno", forbidden=["finance/fund.md"]),
    question("wages", "heron", "pl", kind="none", forbidden=["hr/pay.md"]),
]


class Collection:
    def __init__(self, folder, settings):
        self.folder = folder
        self.settings = settings
        self.baseline = folder / "baseline.json"
        folder.mkdir()
        self.save("company.yaml", COMPANY)
        self.save("private.yaml", {"private": {"files": ["**/hr"]}})
        self.save("questions.yaml", QUESTIONS)
        for name, text in DOCUMENTS.items():
            self.write(name, text)

    def save(self, name, content):
        (self.folder / name).write_text(yaml.safe_dump(content), encoding="utf-8")

    def write(self, name, text):
        path = self.folder / "docs" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"# Note\n\n{text}", encoding="utf-8")

    def run(self, *options, code=0):
        """Run the command in this process, check its exit code and return what it printed."""
        result = CliRunner().invoke(app, ["eval", str(self.folder), *options])
        assert result.exception is None or isinstance(result.exception, SystemExit), result.output
        assert result.exit_code == code, result.output
        return result.output

    def refuses(self, *options):
        """Run the command, which must stop with one line; return it."""
        output = self.run(*options, code=1)
        assert len(output.splitlines()) == 1, output
        return output

    def shown(self):
        return {a.question.id: a.shown for a in evaluate(self.settings, self.folder).answers}


@pytest.fixture
def collection(tmp_path, settings, verified_services, os_client, monkeypatch):
    for name, value in environment(settings).items():
        monkeypatch.setenv(name, value)
    name = f"test{uuid.uuid4().hex[:8]}"
    yield Collection(tmp_path.resolve() / name, settings)
    os_client.indices.delete(index=f"kb-eval-{name}", ignore_unavailable=True)
    with server(settings) as conn:
        conn.execute(f'drop database if exists "kb_eval_{name}" with (force)')


def server(settings, database="postgres"):
    url = settings.database_url.rsplit("/", 1)[0]
    return psycopg.connect(f"{url}/{database}", autocommit=True)


def databases(settings):
    with server(settings) as conn:
        return {name for (name,) in conn.execute("select datname from pg_database")}


def row(output, name):
    """The numbers on the line of the table for this group."""
    [line] = [line for line in output.splitlines() if line.split()[:1] == [name]]
    return line.split()[1:]


# The report


def test_the_report_names_questions_by_id_and_never_quotes_them(collection):
    collection.write("badger.md", "Nothing yet.")
    output = collection.run()
    assert row(output, "all") == ["2", "0.500", "0.500", "0.500"]
    assert row(output, "en") == ["1", "0.000", "0.000", "0.000"]
    assert row(output, "pl") == ["1", "1.000", "1.000", "1.000"]
    missed, unanswered = output.split("Without a right document")
    assert "digging (en, exact): 0 of 1" in missed and "rzeka (" not in missed
    assert "fund (en): 0" in unanswered and "wages (pl): 0" in unanswered
    assert "no baseline" in output
    assert "badger" not in output and "marmot" not in output


def test_a_split_is_compared_with_the_same_split_of_the_baseline(collection):
    collection.run("--split", "check", "--save")  # saves all splits
    saved = json.loads(collection.baseline.read_text())["scores"]
    assert {name: table["all"]["questions"] for name, table in saved.items()} == {
        "all": 2,
        "tune": 1,
        "check": 1,
    }
    collection.write("badger.md", "Nothing any more.")
    assert row(collection.run("--split", "check"), "all")[1:3] == ["1.000", "(+0.000)"]
    output = collection.run("--split", "tune", code=1)
    assert row(output, "en")[:3] == ["1", "0.000", "(-1.000)"]
    assert "WORSE: recall for en fell from 1.000 to 0.000" in output
    assert "rzeka" not in output


def test_worse_scores_can_be_accepted_as_the_new_baseline(collection):
    collection.run("--save")
    collection.write("badger.md", "Nothing any more.")
    collection.run(code=1)
    assert "WORSE" in collection.run("--save")
    assert "WORSE" not in collection.run()


def test_changed_questions_are_not_compared(collection):
    collection.run("--save")
    noted = [QUESTIONS[0] | {"note": "a remark changes nothing"}, *QUESTIONS[1:]]
    collection.save("questions.yaml", noted)
    assert "NOT COMPARED" not in collection.run()
    collection.save("questions.yaml", [QUESTIONS[0] | {"question": "otter"}, *QUESTIONS[1:]])
    output = collection.run()
    assert "NOT COMPARED: the questions have changed" in output
    assert row(output, "en") == ["1", "0.000", "0.000", "0.000"]


def test_skipped_files_are_counted_by_reason(collection):
    (collection.folder / "docs" / "empty.md").write_text(" ")
    collection.write("photo.png", "x")
    collection.write("drawing.png", "x")
    assert "Files skipped or not read: 3 (empty 1, unsupported_type 2)" in collection.run()


CHANGED = (
    "The documents or access rules changed since the baseline,"
    " so a difference may not come from search."
)


@pytest.mark.parametrize("change", ["content", "new file", "private rules", "company config"])
def test_changed_documents_or_rules_are_named_as_a_possible_cause(collection, change):
    collection.run("--save")
    assert CHANGED not in collection.run()
    if change == "content":
        collection.write("finance/fund.md", "The marmot fund holds 13 coins.")
    elif change == "new file":
        collection.write("new.md", "The otter swims.")
    elif change == "private rules":
        collection.save("private.yaml", {"private": {"files": ["**/hr", "**/otter"]}})
    else:
        users = COMPANY["users"] | {"celina": {"email": "celina@example.com", "groups": []}}
        collection.save("company.yaml", COMPANY | {"users": users})
    output = collection.run()
    assert CHANGED in output
    assert row(output, "all")[2] == "(+0.000)"  # still compared


def test_changed_documents_still_fail_after_a_drop(collection):
    collection.run("--save")
    collection.write("badger.md", "Nothing any more.")
    output = collection.run(code=1)
    assert CHANGED in output and "WORSE" in output


def test_a_file_that_became_unreadable_stops_it(collection):
    """Its earlier text is still indexed, but what the scores are based on is no longer known."""
    collection.write("extra.md", "The stoat hides.")
    collection.run("--save")
    path = collection.folder / "docs" / "extra.md"
    path.chmod(0)
    try:
        assert "can't be read" in collection.refuses()
    finally:
        path.chmod(0o644)


def test_a_better_parser_is_no_change_of_the_documents(collection, monkeypatch):
    collection.run("--save")
    monkeypatch.setattr("kb.ingest.scan.PARSER_VERSION", 999)
    monkeypatch.setattr("kb.ingest.reader.chunk", lambda text, **_: [text, "An extra chunk."])
    assert CHANGED not in collection.run()


def test_a_split_without_scored_questions_fails(collection):
    collection.save("questions.yaml", [QUESTIONS[0], QUESTIONS[2] | {"split": "check"}])
    assert "nothing was scored" in collection.run("--split", "check", "--save", code=1).lower()
    assert not collection.baseline.exists()


# Leaks


def test_a_leak_comes_first_and_is_never_saved(collection, monkeypatch):
    collection.run("--save")
    saved = collection.baseline.read_bytes()
    monkeypatch.setattr(
        FileConnection, "access_for", lambda self, path: ["group:everyone", "group:finance"]
    )
    for options in ([], ["--split", "check"], ["--save"]):
        lines = collection.run(*options, code=1).splitlines()
        assert lines[0].startswith("FORBIDDEN: 1 result")
        assert lines[1] == "bruno was shown docs/finance/fund.md (question fund)"
    assert "not saved" in "\n".join(lines)
    assert collection.baseline.read_bytes() == saved


def test_a_forbidden_document_that_no_question_lists_is_noticed_too(collection, settings):
    """A document can't be listed for every question, so the config decides about the others."""
    coins = question("coins", "coins", user="bruno", kind="none")
    collection.save("questions.yaml", [coins, *QUESTIONS[:2]])
    collection.run()
    with server(settings, f"kb_eval_{collection.folder.name}") as conn:
        # An access list that the config doesn't explain, also in the index.
        conn.execute("update documents set access = '{group:everyone}', version = version + 1")
        conn.execute(
            "create function keep() returns trigger language plpgsql as"
            " $$ begin new.access = '{group:everyone}'; return new; end $$"
        )
        conn.execute(
            "create trigger keep before insert or update on documents"
            " for each row execute function keep()"
        )
    output = collection.run(code=1)
    assert "bruno was shown docs/finance/fund.md (question coins)" in output


# An incomplete collection


def test_a_missing_document_stops_it_before_anything_is_created(collection, settings):
    (collection.folder / "docs" / "bobr.md").unlink()
    output = collection.refuses()
    assert "docs/bobr.md" in output and "scripts/fetch-handbook" in output
    assert f"kb_eval_{collection.folder.name}" not in databases(settings)


def test_a_named_document_that_cannot_be_indexed_stops_it(collection):
    (collection.folder / "docs" / "badger.md").write_text(" ")
    output = collection.refuses()
    assert "digging" in output and "docs/badger.md" in output and "empty" in output


@pytest.mark.parametrize("name", ["finance/fund.md", "hr/pay.md"])
def test_a_right_document_that_the_user_may_not_see_stops_it(collection, name):
    collection.save("questions.yaml", [question("coins", "coins", user="bruno", relevant=[name])])
    assert f"Question coins: bruno may not see docs/{name}" in collection.refuses()


def test_a_folder_that_is_listed_only_partly_stops_it(collection):
    folder = collection.folder / "docs" / "locked"
    folder.mkdir()
    folder.chmod(0)
    try:
        assert "'docs'" in collection.refuses()
    finally:
        folder.chmod(0o755)


def test_an_unreadable_file_is_tried_again_by_the_next_run(collection):
    path = collection.folder / "docs" / "badger.md"
    path.chmod(0)
    try:
        assert "item_unreadable" in collection.refuses()
    finally:
        path.chmod(0o644)
    collection.run()


# The same documents give the same results


def test_an_updated_index_gives_the_same_results_as_a_new_one(collection, os_client):
    for number in range(6):
        collection.write(f"otter-{number}.md", f"The badger and otter number {number} swim.")
    collection.shown()
    for number in range(4):
        collection.write(f"otter-{number}.md", "An otter swims.")
    (collection.folder / "docs" / "otter-4.md").unlink()
    updated = collection.shown()
    index = f"kb-eval-{collection.folder.name}"
    # Replaced chunks would still count in the word statistics, and so in the scores.
    assert os_client.indices.stats(index=index)["_all"]["primaries"]["docs"]["deleted"] == 0
    os_client.indices.delete(index=index)
    assert collection.shown() == updated
    assert len(updated["digging"]) == 2


def test_it_recovers_when_only_its_database_was_deleted(collection, settings):
    before = collection.shown()
    collection.write("bobr.md", "Nad rzeką mieszka stary bóbr.")
    collection.shown()
    with server(settings) as conn:
        conn.execute(f'drop database "kb_eval_{collection.folder.name}"')
    assert collection.shown() == before


# Refusals


def test_two_evaluations_of_a_folder_do_not_mix(collection, settings):
    collection.run()
    with server(settings, f"kb_eval_{collection.folder.name}") as conn:
        conn.execute("select pg_advisory_lock(%s)", (WORKER_LOCK,))
        assert "Another evaluation" in collection.refuses()


def test_an_unusable_folder_name_is_refused(tmp_path, settings):
    for name in ("My files", "x" * 51, "ż"):
        with pytest.raises(EvaluationError, match="Rename it"):
            evaluate(settings, tmp_path / name)


def test_problems_of_the_collection_are_one_line(collection):
    collection.save("questions.yaml", [QUESTIONS[0] | {"user": "celina"}])
    assert "celina" in collection.refuses()
    collection.save("questions.yaml", [QUESTIONS[0] | {"question": "x" * 501}])
    assert "digging" in collection.refuses()
    collection.baseline.write_text("{}")
    assert "baseline.json" in collection.refuses()
    collection.baseline.unlink()
    (collection.folder / "private.yaml").unlink()
    assert "private.yaml" in collection.refuses()


def test_it_runs_from_a_folder_reached_through_a_link(collection, tmp_path):
    link = Path(tmp_path) / "link"
    os.symlink(collection.folder, link)
    result = CliRunner().invoke(app, ["eval", str(link)])
    assert result.exit_code == 0, result.output
    assert row(result.output, "all")[1] == "1.000"


def test_documents_can_be_outside_the_folder_of_the_questions(collection, tmp_path):
    (collection.folder / "docs").rename(tmp_path / "elsewhere")
    files = [{"name": "docs", "root": "../elsewhere", "access": {".": ["everyone"]}}]
    collection.save("company.yaml", COMPANY | {"connections": {"files": files}})
    asked = question("digging", "badger") | {"relevant": ["../elsewhere/badger.md"]}
    collection.save("questions.yaml", [asked])
    assert row(collection.run(), "all")[1] == "1.000"
