"""Parse and match the owner's private file rules. When in doubt a path is private."""

import fnmatch
import glob
import os
import posixpath
import re
from collections.abc import Iterable
from dataclasses import dataclass

import yaml

from kb.paths import ConfigError, normalise

_BUILTIN_PATTERNS = (
    ".*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "id_rsa*",
    "id_ed25519*",
    "id_ecdsa*",
)
_KEYS = {"files", "drive"}


def is_builtin_excluded(relative_path: str) -> bool:
    """True for hidden files and folders and for key and certificate files, at any depth."""
    for part in relative_path.split("/"):
        folded = part.casefold()
        if any(fnmatch.fnmatchcase(folded, p) for p in _BUILTIN_PATTERNS):
            return True
    return False


def _strip(entry: str) -> str:
    return entry.rstrip("/") or "/"


def _ancestors(path: str) -> Iterable[str]:
    """The path and every parent folder of it, down to the root."""
    while True:
        yield path
        parent = posixpath.dirname(path)
        if parent == path:
            return
        path = parent


def _is_pattern(entry: str) -> bool:
    return "*" in entry or "?" in entry


def _compile(pattern: str) -> re.Pattern[str]:
    return re.compile(
        glob.translate(normalise(pattern).replace("[", "[[]"), recursive=True, include_hidden=True)
    )


@dataclass(frozen=True)
class _Rule:
    entry: str  # expanded, no trailing slash
    literals: tuple[str, ...]  # normalised path forms; empty for patterns

    def matcher(self):
        if self.literals:
            literals = set(self.literals)
            return lambda p: p in literals
        regex = _compile(self.entry)
        return lambda p: regex.match(p) is not None


def _check_entry(entry: object) -> str:
    if not isinstance(entry, str) or not entry.strip():
        raise ConfigError(f"private entry must be a non-empty string, got {entry!r}")
    if entry != entry.strip():
        raise ConfigError(f"private entry {entry!r} has leading or trailing spaces")
    if entry.startswith("~/"):
        home = os.path.expanduser("~")
        if home.startswith("~"):
            raise ConfigError(f"cannot expand the home folder in {entry!r}")
        entry = home.rstrip("/") + entry[1:]
    if not entry.startswith(("/", "**/")):
        raise ConfigError(f"private entry {entry!r} must start with /, ~/ or **/")
    if ".." in entry.split("/"):
        raise ConfigError(f"private entry {entry!r} must not contain '..'")
    return _strip(entry)


class PrivateRules:
    def __init__(self, rules: list[_Rule], drive: list[str]):
        self._rules = rules
        self._drive = drive
        self._matchers = [r.matcher() for r in rules]

    @classmethod
    def parse(cls, text: str) -> "PrivateRules":
        try:
            doc = yaml.safe_load(text)
        except yaml.YAMLError as e:
            raise ConfigError(f"private rules are not valid YAML: {e}") from e
        if not isinstance(doc, dict) or set(doc) != {"private"}:
            raise ConfigError("private rules need exactly one top-level key: 'private'")
        body = doc["private"]
        if not isinstance(body, dict):
            raise ConfigError("'private' must be a mapping with a 'files' list")
        unknown = sorted(str(k) for k in set(body) - _KEYS)
        if unknown:
            raise ConfigError(f"unknown key(s) under 'private': {', '.join(unknown)}")
        if "files" not in body:
            raise ConfigError("'private' needs a 'files' list (it may be empty)")
        entries = body["files"]
        if not isinstance(entries, list):
            raise ConfigError(f"'files' must be a list, got {entries!r}")
        rules = []
        for raw in entries:
            entry = _check_entry(raw)
            if _is_pattern(entry):
                rules.append(_Rule(entry, ()))
            else:
                forms = {normalise(entry), normalise(os.path.realpath(entry))}
                rules.append(_Rule(entry, tuple(sorted(forms))))
        drive = body.get("drive", [])
        if not isinstance(drive, list) or not all(isinstance(d, str) and d for d in drive):
            raise ConfigError(f"'drive' must be a list of non-empty strings, got {drive!r}")
        return cls(rules, list(drive))

    def _hits(self, path: str) -> list[bool]:
        if not path.startswith("/") or ".." in path.split("/"):
            return [True] * len(self._rules)  # ambiguous: treat as private
        forms = list(_ancestors(normalise(posixpath.normpath(path))))
        return [any(m(f) for f in forms) for m in self._matchers]

    def is_private(self, path: str) -> bool:
        if not path.startswith("/") or ".." in path.split("/"):
            return True
        return any(self._hits(path))

    def unmatched(self, paths: Iterable[str]) -> list[str]:
        used = [False] * len(self._rules)
        for path in paths:
            used = [u or h for u, h in zip(used, self._hits(path), strict=True)]
        return [r.entry for r, u in zip(self._rules, used, strict=True) if not u]

    def to_json(self) -> dict:
        return {
            "files": [{"entry": r.entry, "literals": list(r.literals)} for r in self._rules],
            "drive": list(self._drive),
        }

    @classmethod
    def from_json(cls, body: dict) -> "PrivateRules":
        try:
            rules = [_Rule(f["entry"], tuple(f["literals"])) for f in body["files"]]
            drive = list(body["drive"])
            for r in rules:
                ok = isinstance(r.entry, str) and all(isinstance(x, str) for x in r.literals)
                if not ok or bool(r.literals) == _is_pattern(r.entry):
                    raise ConfigError(f"stored private rule {r.entry!r} is malformed")
        except (KeyError, TypeError) as e:
            raise ConfigError(f"stored private rules are malformed: {e!r}") from e
        return cls(rules, drive)
