"""Measure how well search answers a fixed set of questions."""

from dataclasses import MISSING, dataclass, fields
from pathlib import Path

from kb.access.paths import ConfigError, load_yaml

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
    if q.kind == "none" and documents:
        raise ConfigError(f"{where} is of kind none, so it can't have documents")
    if q.kind != "none" and not documents:
        raise ConfigError(f"{where} has no document that answers it")
    return q
