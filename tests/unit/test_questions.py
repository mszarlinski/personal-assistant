"""The loader of evaluation questions refuses anything that would spoil a score unnoticed."""

import pytest
import yaml

from kb.access.paths import ConfigError
from kb.evaluation import Question, load_questions

GOOD = {
    "id": "wifi",
    "language": "pl",
    "user": "ana",
    "question": "hasło dla gości",
    "relevant": ["polish/siec.md"],
    "forbidden": [],
    "kind": "paraphrase",
    "split": "tune",
}


def load(tmp_path, *entries):
    path = tmp_path / "questions.yaml"
    path.write_text(yaml.safe_dump(list(entries), allow_unicode=True), encoding="utf-8")
    return load_questions(path)


def test_reads_every_field_and_an_optional_note(tmp_path):
    first, second = load(tmp_path, GOOD, GOOD | {"id": "b", "note": "no accents"})
    assert first == Question(**GOOD)
    assert first.note == ""
    assert second.note == "no accents"


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"extra": 1}, "extra"),
        ({"id": ""}, "id"),
        ({"id": 7}, "id"),
        ({"language": "de"}, "language"),
        ({"user": None}, "user"),
        ({"question": "  "}, "question"),
        ({"kind": "hard"}, "kind"),
        ({"kind": ["none"]}, "kind"),
        ({"split": "test"}, "split"),
        ({"note": 1}, "note"),
        ({"relevant": "polish/siec.md"}, "relevant"),
        ({"relevant": [""]}, "relevant"),
        ({"forbidden": None}, "forbidden"),
        ({"relevant": ["a.md", "a.md"]}, "twice"),
        ({"forbidden": ["polish/siec.md"]}, "twice"),
        ({"relevant": []}, "no document"),
        ({"kind": "none"}, "none"),
    ],
)
def test_refuses_a_wrong_entry_and_names_it(tmp_path, change, message):
    with pytest.raises(ConfigError, match=message):
        load(tmp_path, GOOD | change)


@pytest.mark.parametrize("key", GOOD)
def test_refuses_a_missing_key(tmp_path, key):
    with pytest.raises(ConfigError, match=key):
        load(tmp_path, {k: v for k, v in GOOD.items() if k != key})


def test_refuses_duplicate_ids(tmp_path):
    with pytest.raises(ConfigError, match="wifi"):
        load(tmp_path, GOOD, GOOD | {"question": "inne pytanie"})


@pytest.mark.parametrize("text", ["", "[]", "id: a", "- just text", "- {id: a, id: b}", "[", "- 1"])
def test_refuses_a_file_that_is_not_a_list_of_questions(tmp_path, text):
    path = tmp_path / "questions.yaml"
    path.write_text(text)
    with pytest.raises(ConfigError):
        load_questions(path)


def test_a_question_nobody_may_answer_needs_only_forbidden_documents(tmp_path):
    [q] = load(tmp_path, GOOD | {"relevant": [], "forbidden": ["a.md"]})
    assert (q.relevant, q.forbidden) == ([], ["a.md"])


def test_a_question_without_an_answer_may_name_forbidden_documents(tmp_path):
    entry = GOOD | {"kind": "none", "relevant": [], "forbidden": ["hr/pay.md"]}
    assert load(tmp_path, entry) == [Question(**entry)]
