"""Parse and match the owner's private file rules. When in doubt a path is private."""

import fnmatch
import glob
import os
import posixpath
import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass

from kb.paths import ConfigError, load_yaml, normalise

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


_DATA_VOLUME = "/System/Volumes/Data"


def _canon(path: str, strip_data_volume: bool = True) -> str:
    """Collapse repeated slashes and '.' segments; optionally treat the macOS data volume
    (any letter case) as the root."""
    path = posixpath.normpath("/" + path.lstrip("/"))
    head = path[: len(_DATA_VOLUME)].casefold()
    if strip_data_volume and head == _DATA_VOLUME.casefold():
        rest = path[len(_DATA_VOLUME) :]
        if not rest or rest.startswith("/"):
            path = rest or "/"
    return path


def _ancestors(path: str) -> Iterable[str]:
    """The path and every parent folder of it, down to the root."""
    while True:
        yield path
        parent = posixpath.dirname(path)
        if parent == path:
            return
        path = parent


def _is_wild(segment: str) -> bool:
    return "*" in segment or "?" in segment


def _forms(path: str) -> set[str]:
    """Normalised literal and resolved forms of a rule path."""
    return {normalise(_canon(path)), normalise(_canon(os.path.realpath(path)))}


@dataclass(frozen=True)
class _Rule:
    entry: str  # expanded and cleaned, no trailing slash
    literals: tuple[str, ...]  # normalised path forms; empty for patterns
    patterns: tuple[tuple[str, str], ...]  # (literal prefix, wildcard remainder); empty for paths

    def matcher(self):
        if self.literals:
            literals = set(self.literals)
            return lambda p: p in literals
        compiled = [
            (
                prefix,
                re.compile(
                    glob.translate(rest.replace("[", "[[]"), recursive=True, include_hidden=True)
                ),
            )
            for prefix, rest in self.patterns
        ]

        def match(p: str) -> bool:
            return any(
                p.startswith(prefix) and regex.match(p[len(prefix) :]) is not None
                for prefix, regex in compiled
            )

        return match


def _bad_char(text: str) -> bool:
    return any(unicodedata.category(c) in ("Cc", "Cs", "Zl", "Zp") for c in text)


def _ambiguous(path: str) -> bool:
    return not path.startswith("/") or ".." in path.split("/") or _bad_char(path)


def _make_rule(entry: object) -> _Rule:
    if not isinstance(entry, str) or not entry.strip():
        raise ConfigError(f"private entry must be a non-empty string, got {entry!r}")
    if _bad_char(entry):
        raise ConfigError(f"private entry {entry!r} contains a control character")
    if entry != entry.strip():
        raise ConfigError(f"private entry {entry!r} has leading or trailing spaces")
    original = entry
    if entry.startswith("~/"):
        home = os.path.expanduser("~")
        if home.startswith("~"):
            raise ConfigError(f"cannot expand the home folder in {entry!r}")
        entry = home.rstrip("/") + entry[1:]
    if not entry.startswith(("/", "**/")):
        raise ConfigError(f"private entry {original!r} must start with /, ~/ or **/")
    segments = [s for s in entry.split("/") if s not in ("", ".")]
    if ".." in segments:
        raise ConfigError(f"private entry {original!r} must not contain '..'")
    for seg in segments:
        if "**" in seg and seg != "**":
            raise ConfigError(f"private entry {original!r}: '**' must be a whole folder name")
    if not any(_is_wild(s) for s in segments):
        path = "/" + "/".join(segments)
        return _Rule(path, tuple(sorted(_forms(path))), ())
    first = next(i for i, s in enumerate(segments) if _is_wild(s))
    prefix = "/" + "/".join(segments[:first])
    rest = normalise("/" + "/".join(segments[first:]))
    prefixes = {_canon(prefix)} | {_canon(os.path.realpath(prefix))}
    patterns = tuple(sorted((normalise(p).rstrip("/"), rest) for p in prefixes))
    lone = segments == ["**"]
    cleaned = "/".join(segments) if segments[0] == "**" and not lone else "/" + "/".join(segments)
    return _Rule(cleaned, (), patterns)


def _drive(value: object) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(d, str) and d for d in value):
        raise ConfigError(f"'drive' must be a list of non-empty strings, got {value!r}")
    return list(value)


class PrivateRules:
    def __init__(self, rules: list[_Rule], drive: list[str]):
        self._rules = rules
        self._drive = drive
        self._matchers = [r.matcher() for r in rules]

    @classmethod
    def parse(cls, text: str) -> "PrivateRules":
        doc = load_yaml(text)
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
        return cls([_make_rule(e) for e in entries], _drive(body.get("drive", [])))

    def _hits(self, path: str) -> list[bool]:
        if _ambiguous(path):
            return [True] * len(self._rules)
        # Rules above the data volume (/System) must cover paths beneath it, and rules written
        # without the prefix must cover paths with it: check both spellings.
        forms = {
            f
            for strip in (False, True)
            for f in _ancestors(normalise(_canon(path, strip_data_volume=strip)))
        }
        return [any(m(f) for f in forms) for m in self._matchers]

    def is_private(self, path: str) -> bool:
        """True if the path, or any parent folder of it, matches a rule.

        Callers must pass a real, absolute path: symlinks are not resolved here. A relative
        path, or one containing '..' or a control character, is ambiguous and counts as private.
        """
        if _ambiguous(path):
            return True
        return any(self._hits(path))

    def unmatched(self, paths: Iterable[str]) -> list[str]:
        used = [False] * len(self._rules)
        for path in paths:
            used = [u or h for u, h in zip(used, self._hits(path), strict=True)]
        return [r.entry for r, u in zip(self._rules, used, strict=True) if not u]

    def to_json(self) -> dict:
        return {
            "files": [
                {
                    "entry": r.entry,
                    "literals": list(r.literals),
                    "patterns": [{"prefix": p, "rest": rest} for p, rest in r.patterns],
                }
                for r in self._rules
            ],
            "drive": list(self._drive),
        }

    @classmethod
    def from_json(cls, body: dict) -> "PrivateRules":
        """Rebuild rules from `to_json` output; anything unexpected is an error."""

        def bad(why: str) -> ConfigError:
            return ConfigError(f"stored private rules are malformed: {why}")

        def strings(value: object, what: str) -> list[str]:
            if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
                raise bad(f"{what} must be a list of strings")
            return value

        if not isinstance(body, dict) or not isinstance(body.get("files"), list):
            raise bad("'files' must be a list")
        rules = []
        for f in body["files"]:
            if not isinstance(f, dict):
                raise bad("each file rule must be a mapping")
            entry = f.get("entry")
            if not isinstance(entry, str) or not entry.startswith(("/", "**/")) or _bad_char(entry):
                raise bad(f"invalid entry {entry!r}")
            if ".." in entry.split("/"):
                raise bad(f"invalid entry {entry!r}")
            literals = strings(f.get("literals"), "literals")
            raw = f.get("patterns")
            if not isinstance(raw, list) or not all(
                isinstance(x, dict)
                and isinstance(x.get("prefix"), str)
                and isinstance(x.get("rest"), str)
                for x in raw
            ):
                raise bad(f"patterns of {entry!r} must be a list of prefix/rest mappings")
            patterns = [(x["prefix"], x["rest"]) for x in raw]
            if bool(literals) == bool(patterns) or bool(patterns) != any(
                _is_wild(s) for s in entry.split("/")
            ):
                raise bad(
                    f"rule {entry!r} must hold either literals or patterns, matching its form"
                )
            for lit in literals:
                if not lit.startswith("/") or normalise(_canon(lit)) != lit:
                    raise bad(f"invalid literal {lit!r} in {entry!r}")
            for prefix, rest in patterns:
                if (
                    (prefix and (prefix == "/" or normalise(_canon(prefix)) != prefix))
                    or not rest.startswith("/")
                    or normalise(rest) != rest
                    or any(seg in ("", ".", "..") for seg in rest.split("/")[1:])
                ):
                    raise bad(f"invalid pattern in {entry!r}")
            rules.append(_Rule(entry, tuple(literals), tuple(patterns)))
        return cls(rules, _drive(body.get("drive")))
