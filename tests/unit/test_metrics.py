"""The scores of `kb eval`, with values worked out by hand, and the limit for a drop."""

from math import log2

import pytest

from kb.evaluation import Answer, Question, drops, ndcg_at, recall_at, reciprocal_rank, scores


def answer(ranked, relevant, language="en", kind="exact", split="tune"):
    question = Question("q", language, "ana", "badger", relevant, [], kind, split)
    return Answer(question, ranked, [])


def test_metrics():
    ranked, relevant = ["x", "a", "y", "b"], {"a", "b"}
    assert recall_at(ranked, relevant) == 1.0
    assert recall_at(ranked, relevant, k=2) == 0.5
    assert reciprocal_rank(ranked, relevant) == 0.5
    assert ndcg_at(ranked, relevant) == pytest.approx(
        (1 / log2(3) + 1 / log2(5)) / (1 + 1 / log2(3))
    )


def test_only_the_first_ten_results_count():
    ranked = [f"x{n}" for n in range(10)] + ["a"]
    assert recall_at(ranked, {"a"}) == reciprocal_rank(ranked, {"a"}) == ndcg_at(ranked, {"a"}) == 0


def test_no_results_score_zero():
    assert recall_at([], {"a"}) == reciprocal_rank([], {"a"}) == ndcg_at([], {"a"}) == 0


def test_a_perfect_ranking_scores_one_even_with_more_relevant_documents_than_places():
    assert ndcg_at(["a", "b"], {"a", "b"}) == 1
    assert ndcg_at(["a", "b"], {"a", "b", "c"}, k=2) == 1


def test_scores_are_averages_for_all_questions_each_language_and_each_kind():
    answers = [
        answer(["a"], ["a"]),
        answer(["x", "a"], ["a"], kind="forms"),
        answer([], ["a"], language="pl"),
        answer(["x"], [], kind="none"),  # no right document, so in no average
    ]
    result = scores(answers)
    assert list(result) == ["all", "en", "pl", "exact", "forms"]
    assert result["all"]["questions"] == 3
    assert result["all"]["recall"] == pytest.approx(2 / 3)
    assert result["en"] == {
        "questions": 2,
        "recall": 1.0,
        "MRR": 0.75,
        "nDCG": pytest.approx((1 + 1 / log2(3)) / 2),
    }
    assert result["pl"] == {"questions": 1, "recall": 0.0, "MRR": 0.0, "nDCG": 0.0}
    assert result["exact"]["recall"] == 0.5


def table(**changes):
    """Scores of both languages; `en_recall=0.4` changes one of them."""
    made = {name: {"questions": 9, "recall": 0.5, "MRR": 0.5, "nDCG": 0.5} for name in ("en", "pl")}
    for key, value in changes.items():
        language, metric = key.split("_")
        made[language][metric] = value
    return made


@pytest.mark.parametrize("language", ["en", "pl"])
@pytest.mark.parametrize("metric", ["recall", "nDCG"])
def test_a_drop_of_more_than_the_limit_is_found_for_each_metric(language, metric):
    name = f"{language}_{metric}"
    assert drops(table(**{name: 0.479}), table()) == [(language, metric, 0.5, 0.479)]
    assert drops(table(**{name: 0.48}), table()) == []  # exactly the limit
    assert drops(table(**{name: 0.9}), table()) == []


def test_mrr_alone_does_not_count_as_a_drop():
    assert drops(table(en_MRR=0.1), table()) == []


def test_a_lower_rank_alone_is_a_drop():
    """Everything is still found, but lower down: recall can't see it."""
    before = scores([answer(["a", "x", "y"], ["a"])])
    after = scores([answer(["x", "y", "a"], ["a"])])
    assert after["en"]["recall"] == before["en"]["recall"] == 1
    assert drops(after, before) == [("en", "nDCG", 1.0, 0.5)]
