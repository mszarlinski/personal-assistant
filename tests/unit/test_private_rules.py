import json
import os
from pathlib import Path

import pytest
import yaml

from kb.paths import ConfigError, normalise
from kb.private_rules import PrivateRules, is_builtin_excluded


def rules(*files):
    return PrivateRules.parse(yaml.safe_dump({"private": {"files": list(files)}}))


@pytest.mark.parametrize(
    "entry,path,expected",
    [
        ("/c/hr/", "/c/hr/a.md", True),
        ("/c/hr", "/c/hr/deep/er/a.md", True),
        ("/c/hr", "/c/hr-public/a.md", False),
        ("/c/HR", "/c/hr/a.md", True),
        ("/c/a.md", "/c/a.md", True),
        ("**/*salary*", "/c/x/Salary.xlsx", True),
        ("**/*salary*", "/c/salary-2025/notes.md", True),
        ("/c/*.md", "/c/x/a.md", False),
        ("/c/*.md", "/c/a.md", True),
        ("/c/*/x", "/c/a/b/x", False),
        ("/c/**/x", "/c/a/b/x", True),
        ("/c/[old]/", "/c/[old]/a.md", True),
        ("/c/[old]*", "/c/o/a.md", False),
        ("/c/Zaz\u0307o\u0301\u0142c\u0301", "/c/Za\u017c\u00f3\u0142\u0107/a.md", True),
        ("/", "/c/a.md", True),
    ],
)
def test_matching(entry, path, expected):
    assert rules(entry).is_private(path) is expected


@pytest.mark.parametrize("path", ["relative/a.md", "", "/c/../d/a.md"])
def test_ambiguous_paths_are_private(path):
    assert rules("/zzz").is_private(path)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "private: {}",
        "private: {files: hr}",
        "private: {files: [hr/]}",
        "private: {files: [], fils: []}",
        "private: {files: [''] }",
        "private: [",
        "files: []",
        "private: {files: [], extra: 1}\nother: 1",
        "private: {files: [1]}",
        "private: {files: [null]}",
        "private: {files: ['/c/../x']}",
        "private: {files: ['**/../x']}",
        "private: {files: [], drive: [1]}",
        "private: {files: [], drive: ['']}",
        "private: {files: [], drive: x}",
        "private: {files: ['~']}",
        "private: {files: ['~user/x']}",
    ],
)
def test_invalid_files_are_rejected(text):
    with pytest.raises(ConfigError):
        PrivateRules.parse(text)


def test_error_names_the_entry():
    with pytest.raises(ConfigError, match="hr/"):
        rules("hr/")
    with pytest.raises(ConfigError, match="fils"):
        PrivateRules.parse("private: {files: [], fils: []}")


def test_empty_list_is_valid():
    assert not rules().is_private("/c/a.md")


def test_drive_is_accepted_and_stored():
    r = PrivateRules.parse("private: {files: [], drive: ['finance-folder']}")
    assert r.to_json()["drive"] == ["finance-folder"]


def test_home_is_expanded_at_parse_time():
    r = rules("~/secret")
    home = os.path.expanduser("~")
    assert r.is_private(f"{home}/secret/a.md")
    assert json.dumps(r.to_json()).count("~") == 0


def test_unmatched_lists_rules_that_hit_nothing():
    assert rules("/c/hr", "/c/typo").unmatched(["/c/hr/a.md"]) == ["/c/typo"]
    assert rules("/c/hr/").unmatched([]) == ["/c/hr"]


def test_symlinked_folder_rule_matches_real_path(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    r = rules(str(link))
    assert r.is_private(str(real / "a.md"))
    assert r.is_private(str(link / "a.md"))


def test_json_round_trip_matches_the_same_paths(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    r = rules(str(link), "/c/HR", "**/*salary*")
    again = PrivateRules.from_json(json.loads(json.dumps(r.to_json())))
    for p in [str(real / "a.md"), "/c/hr/x", "/d/Salary.csv", "/d/other.md"]:
        assert again.is_private(p) is r.is_private(p)
    assert again.to_json() == r.to_json()


def test_from_json_does_not_touch_the_filesystem(monkeypatch):
    body = rules("/c/hr", "**/*x*").to_json()

    def boom(*a, **k):
        raise AssertionError("filesystem or home access")

    monkeypatch.setattr(os.path, "realpath", boom)
    monkeypatch.setattr(os.path, "expanduser", boom)
    assert PrivateRules.from_json(body).is_private("/c/hr/a")


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"files": [{"entry": "/c"}], "drive": []},
        {"files": [{"entry": "/c", "literals": []}], "drive": []},
        {"files": [{"entry": "/c*", "literals": ["/c*"]}], "drive": []},
        {"files": [{"entry": 1, "literals": []}], "drive": []},
        {"files": None, "drive": []},
    ],
)
def test_from_json_rejects_malformed_bodies(body):
    with pytest.raises(ConfigError):
        PrivateRules.from_json(body)


def test_normalise():
    assert normalise("/HR/Za\u017c") == normalise("/hr/Zaz\u0307")


@pytest.mark.parametrize(
    "rel,expected",
    [
        (".env", True),
        (".git/config", True),
        ("a/.hidden/b.md", True),
        ("server.pem", True),
        ("SERVER.PEM", True),
        ("a/x.key", True),
        ("a.p12", True),
        ("a.pfx", True),
        ("id_rsa", True),
        ("id_rsa.pub", True),
        ("id_ed25519", True),
        ("id_ecdsa", True),
        ("a/b.md", False),
        ("keynote.md", False),
    ],
)
def test_builtin_exclusions(rel, expected):
    assert is_builtin_excluded(rel) is expected


def test_example_file_parses():
    text = (Path(__file__).resolve().parents[2] / "config" / "private.yaml.example").read_text()
    r = PrivateRules.parse(text)
    assert r.is_private("/srv/company/hr/a.md")
    assert r.is_private("/x/Salary.xlsx")
