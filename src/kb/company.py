"""Parse the company config: users, groups and which groups see which folders."""

import os
import posixpath
import re
from dataclasses import dataclass, field
from pathlib import Path

from kb.paths import ConfigError, canon, has_control, load_yaml, normalise

_NAME = re.compile(r"[a-z0-9_-]+")


@dataclass
class User:
    email: str
    groups: list[str]


@dataclass
class FileConnection:
    name: str
    root: str  # absolute, symlinks resolved
    access: dict[str, list[str]]  # folder relative to root ("." for the root) -> groups

    def access_for(self, path: str) -> list[str]:
        """Principals for a file: the most specific mapped folder wins; no mapping means nobody."""
        if not posixpath.isabs(path) or ".." in path.split("/"):
            return []
        path = normalise(canon(path))
        best, groups = -1, []
        for folder, folder_groups in self.access.items():
            base = normalise(canon(posixpath.join(self.root, folder)))
            if _under(path, base) and len(base) > best:
                best, groups = len(base), folder_groups
        return sorted(f"group:{g}" for g in groups)


def _under(path: str, base: str) -> bool:
    return path == base or path.startswith(base.rstrip("/") + "/")


def _name(value: object, what: str) -> str:
    if not isinstance(value, str) or not _NAME.fullmatch(value):
        raise ConfigError(f"{what} {value!r} must match [a-z0-9_-]+")
    return value


def _mapping(value: object, what: str, keys: set[str]) -> dict:
    if not isinstance(value, dict):
        raise ConfigError(f"{what} must be a mapping")
    unknown = sorted(str(k) for k in set(value) - keys)
    missing = sorted(keys - set(value))
    if unknown:
        raise ConfigError(f"unknown key(s) in {what}: {', '.join(unknown)}")
    if missing:
        raise ConfigError(f"{what} is missing: {', '.join(missing)}")
    return value


def _users(raw: object) -> dict[str, User]:
    if not isinstance(raw, dict):
        raise ConfigError("'users' must be a mapping")
    users, emails = {}, {}
    for key, entry in raw.items():
        name = _name(key, "user name")
        entry = _mapping(entry, f"user {name!r}", {"email", "groups"})
        email = entry["email"]
        if not isinstance(email, str) or not email.strip() or has_control(email):
            raise ConfigError(f"user {name!r} needs a non-blank email without control characters")
        email = email.strip()
        if email.casefold() in emails:
            raise ConfigError(f"users {emails[email.casefold()]!r} and {name!r} share an email")
        emails[email.casefold()] = name
        groups = entry["groups"]
        if not isinstance(groups, list):
            raise ConfigError(f"'groups' of user {name!r} must be a list")
        users[name] = User(email, sorted({_name(g, f"group of user {name!r}") for g in groups}))
    return users


def _connection(entry: object, resolve_root) -> FileConnection:
    if not isinstance(entry, dict):
        raise ConfigError("each file connection must be a mapping")
    name = _name(entry.get("name"), "connection name")
    entry = _mapping(entry, f"connection {name!r}", {"name", "root", "access"})
    root = entry["root"]
    if not isinstance(root, str) or not root.strip() or has_control(root):
        raise ConfigError(f"connection {name!r} needs a root without control characters")
    root = resolve_root(root, name)
    raw_access = entry["access"]
    if not isinstance(raw_access, dict):
        raise ConfigError(f"'access' of connection {name!r} must be a mapping")
    access, seen = {}, set()
    for folder, groups in raw_access.items():
        what = f"access folder {folder!r} of connection {name!r}"
        if not isinstance(folder, str) or not folder.strip():
            raise ConfigError(f"{what} must be a non-empty string")
        if has_control(folder):
            raise ConfigError(f"{what} contains a control character")
        if folder != folder.strip():
            raise ConfigError(f"{what} has leading or trailing spaces")
        if "*" in folder or "?" in folder:
            raise ConfigError(
                f"{what} uses a wildcard; a folder already covers everything beneath it"
            )
        clean = posixpath.normpath(folder)
        if posixpath.isabs(clean) or clean == ".." or clean.startswith("../"):
            raise ConfigError(f"{what} is outside the root")
        if normalise(clean) in seen:
            raise ConfigError(f"{what} is listed twice")
        seen.add(normalise(clean))
        if not isinstance(groups, list):
            raise ConfigError(f"groups of {what} must be a list")
        access[clean] = sorted({_name(g, f"group in {what}") for g in groups})
    return FileConnection(name, root, access)


@dataclass
class Company:
    users: dict[str, User]
    connections: list[FileConnection]
    warnings: list[str] = field(default_factory=list, compare=False)  # not stored

    @classmethod
    def parse(cls, text: str, base_dir: Path) -> "Company":
        """Parse company.yaml; relative roots are taken from base_dir and must exist."""

        def resolve(root: str, name: str) -> str:
            path = Path(os.path.expanduser(root))
            path = os.path.realpath(path if path.is_absolute() else Path(base_dir) / path)
            if not os.path.isdir(path):
                raise ConfigError(f"root of connection {name!r} is not a folder: {root!r}")
            return path

        company = cls._build(load_yaml(text), resolve)
        members = {g for u in company.users.values() for g in u.groups}
        for c in company.connections:
            for folder, groups in c.access.items():
                path = posixpath.normpath(posixpath.join(c.root, folder))
                # Files are listed by their real path, so they would never match a link's path.
                if normalise(os.path.realpath(path)) != normalise(path):
                    raise ConfigError(
                        f"access folder {folder!r} of connection {c.name!r} is or passes through"
                        " a link; name the real folder instead"
                    )
                nobody = ": nobody sees the folder" if members.isdisjoint(groups) else ""
                for g in groups:
                    if g not in members:
                        company.warnings.append(
                            f"group {g!r} named by folder {folder!r} of {c.name!r} has no members"
                            + nobody
                        )
                if not os.path.isdir(path):
                    company.warnings.append(
                        f"folder {folder!r} of connection {c.name!r} does not exist on disk"
                    )
        return company

    @classmethod
    def _build(cls, doc: object, resolve_root) -> "Company":
        doc = _mapping(doc, "the company file", {"users", "connections"})
        users = _users(doc["users"])
        files = _mapping(doc["connections"], "'connections'", {"files"})["files"]
        if not isinstance(files, list):
            raise ConfigError("'connections.files' must be a list")
        connections = [_connection(e, resolve_root) for e in files]
        for i, a in enumerate(connections):
            for b in connections[:i]:
                if a.name == b.name:
                    raise ConfigError(f"connection name {a.name!r} is used twice")
                ra, rb = normalise(canon(a.root)), normalise(canon(b.root))
                if _under(ra, rb) or _under(rb, ra):
                    raise ConfigError(f"roots of connections {b.name!r} and {a.name!r} overlap")
        return cls(users, connections)

    def connection(self, name: str) -> FileConnection | None:
        return next((c for c in self.connections if c.name == name), None)

    def to_json(self) -> dict:
        return {
            "users": {n: {"email": u.email, "groups": u.groups} for n, u in self.users.items()},
            "connections": {
                "files": [
                    {"name": c.name, "root": c.root, "access": c.access} for c in self.connections
                ]
            },
        }

    @classmethod
    def from_json(cls, body: object) -> "Company":
        """Rebuild from `to_json` output without touching the filesystem; reject anything odd."""

        def resolve(root: str, name: str) -> str:
            if not posixpath.isabs(root) or posixpath.normpath(root) != root:
                raise ConfigError(f"stored root of connection {name!r} is malformed")
            return root

        try:
            return cls._build(body, resolve)
        except ConfigError as e:
            raise ConfigError(f"stored company config is malformed: {e}") from e
