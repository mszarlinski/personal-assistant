"""Acceptance tests for Task 12: the test collection and its questions.

They check the real collection, so they fail while it or the downloaded pages are missing.
"""

import subprocess
import unicodedata
from pathlib import Path

import yaml

from kb.access.company import Company
from kb.access.private_rules import PrivateRules
from kb.connectors.filesystem import FilesystemConnector
from kb.ingest.content import Skip, parse

REPO = Path(__file__).resolve().parents[2]
FOLDER = REPO / "eval" / "handbook"
KINDS = {"exact", "forms", "paraphrase", "cross-language", "near-duplicate", "stale", "none"}
SPLITS = {"tune", "check"}


def questions():
    path = FOLDER / "questions.yaml"
    assert path.is_file(), "eval/handbook/questions.yaml is missing"
    from kb.evaluation import load_questions

    loaded = load_questions(path)
    written = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert [q.id for q in loaded] == [q["id"] for q in written]
    return loaded


def downloaded_pages():
    found = [
        p
        for p in (FOLDER / "downloaded").rglob("*.md")
        if p.is_file() and p.stat().st_size and not p.name.upper().startswith("LICEN")
    ]
    assert found, "no handbook pages in eval/handbook/downloaded: run scripts/fetch-handbook"
    return found


def test_AT_12_1_there_are_enough_questions_of_every_sort():
    """Search quality: at least a third of the questions are in Polish. Questions cover exact
    terms, paraphrases, near-duplicates, stale pages, and questions with no answer available."""
    asked = questions()
    assert len(asked) >= 60
    assert len({q.id for q in asked}) == len(asked)
    texts = {(q.user, " ".join(q.question.casefold().split())) for q in asked}
    assert len(texts) == len(asked), "a user asks the same question twice"

    by_language = {lang: [q for q in asked if q.language == lang] for lang in ("en", "pl")}
    assert sum(map(len, by_language.values())) == len(asked), "a language is neither en nor pl"
    assert 3 * len(by_language["pl"]) >= len(asked)
    for language, some in by_language.items():
        assert {q.kind for q in some} == KINDS, language
        assert {q.split for q in some} == SPLITS, language
    assert [q.id for q in asked if q.kind == "none" and q.relevant] == []
    unanswered = [q.id for q in asked if q.kind != "none" and not (q.relevant or q.forbidden)]
    assert unanswered == [], "only questions of kind none may have no document"


def test_AT_12_2_every_answer_exists_and_permissions_are_as_stated():
    """Search quality: questions have known relevant documents, and some have no answer available
    to that user."""
    asked = questions()
    downloaded_pages()
    company = Company.parse((FOLDER / "company.yaml").read_text(encoding="utf-8"), FOLDER)
    rules = PrivateRules.parse((FOLDER / "private.yaml").read_text(encoding="utf-8"))

    def listed(rules):
        """Who may see each file that a sync would find, by path."""
        access = {}
        for connection in company.connections:
            for item in FilesystemConnector(connection, rules).list_items().items:
                access.setdefault(item.source_id, set()).update(item.access)
        return access

    everything, shareable = listed(PrivateRules([], [])), listed(rules)
    problems = []
    for q in asked:
        if q.user not in company.users:
            problems.append(f"{q.id}: there is no user {q.user}")
            continue
        principals = {f"user:{q.user}", *(f"group:{g}" for g in company.users[q.user].groups)}
        for may_see, paths in ((True, q.relevant), (False, q.forbidden)):
            for relative in paths:
                path = unicodedata.normalize("NFC", str(FOLDER / relative))
                if path not in everything:
                    problems.append(f"{q.id}: {relative} is missing (see scripts/fetch-handbook)")
                    continue
                try:
                    parse(Path(path).name, Path(path).read_bytes())
                except Skip as e:
                    problems.append(f"{q.id}: {relative} can't be indexed ({e.reason})")
                if bool(shareable.get(path, set()) & principals) != may_see:
                    actual = "can't" if may_see else "can"
                    problems.append(f"{q.id}: {q.user} {actual} see {relative}")
    assert problems == []
    assert any(q.relevant for q in asked) and any(q.forbidden for q in asked)


def git(*args, stdin="", ok=(0,)):
    done = subprocess.run(
        ["git", *args], cwd=REPO, input=stdin, capture_output=True, text=True, check=False
    )
    assert done.returncode in ok, done.stderr
    return done.stdout


def test_AT_12_3_no_downloaded_handbook_page_is_tracked_by_git():
    """Private data: the handbook's pages are not committed; a script downloads them."""
    names = [str(p.relative_to(REPO)) for p in downloaded_pages()]
    assert git("ls-files", "--", "eval/*/downloaded/*") == ""
    # It answers 1 if nothing is ignored.
    ignored = git("check-ignore", "-z", "--stdin", stdin="\0".join(names), ok=(0, 1))
    assert set(names) <= set(ignored.split("\0")), "git would add downloaded pages"

    # A copy under another name counts too, and so does one that was deleted again.
    blobs = {line.split()[0] for line in git("rev-list", "--objects", "HEAD").splitlines()}
    blobs |= {line.split()[1] for line in git("ls-files", "--stage").splitlines()}
    hashes = git("hash-object", "--stdin-paths", stdin="\n".join(names)).split()
    assert [n for n, blob in zip(names, hashes, strict=True) if blob in blobs] == []
