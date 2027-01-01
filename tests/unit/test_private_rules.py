import json
import os
from pathlib import Path

import pytest
import yaml
from hypothesis import given, settings
from hypothesis import strategies as st

from kb.access.paths import ConfigError, normalise
from kb.access.private_rules import PrivateRules, is_builtin_excluded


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


# ---- fix round 1 ----


def parse_files(*files, drive=None):
    body = {"files": list(files)}
    if drive is not None:
        body["drive"] = drive
    return PrivateRules.parse(yaml.safe_dump({"private": body}))


@pytest.mark.parametrize(
    "text",
    [
        "private: {files: [/a]}\nprivate: {files: []}",
        "private:\n  files: [/a]\n  files: []",
        "private: {files: [2025-13-45]}",
        "private: {files: [/a, 2025-01-01]}",
    ],
)
def test_c1_duplicate_keys_and_yaml_value_errors_are_rejected(text):
    with pytest.raises(ConfigError):
        PrivateRules.parse(text)


def test_i1_pattern_through_a_symlink_matches_the_real_path(tmp_path):
    real = tmp_path / "real"
    (real / "hr").mkdir(parents=True)
    link = tmp_path / "link"
    link.symlink_to(real)
    assert parse_files(f"{link}/hr/*.md").is_private(str(real / "hr" / "a.md"))
    assert parse_files(f"{link}/**").is_private(str(real / "hr" / "a.md"))
    assert parse_files(f"{link}/hr/*.md").is_private(str(link / "hr" / "a.md"))
    assert not parse_files(f"{link}/hr/*.md").is_private(str(real / "hr" / "a.txt"))


def test_i1_resolved_prefix_with_wildcard_characters_is_literal(tmp_path):
    real = tmp_path / "a*b"
    real.mkdir()
    (tmp_path / "axb").mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    r = parse_files(f"{link}/*.md")
    assert r.is_private(str(real / "x.md"))
    assert not r.is_private(str(tmp_path / "axb" / "x.md"))


def test_i1_pattern_round_trips_through_json(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    r = parse_files(f"{link}/*.md")
    again = PrivateRules.from_json(json.loads(json.dumps(r.to_json())))
    assert again.is_private(str(real / "a.md"))


@pytest.mark.parametrize(
    "entry,path",
    [("**/hr", "/hr/a.md"), ("**/*salary*", "/salary.xlsx"), ("**/hr", "/x/hr/a.md")],
)
def test_i2_leading_double_star_matches_directly_under_root(entry, path):
    assert parse_files(entry).is_private(path)


@pytest.mark.parametrize("entry", ["/c/**.md", "/c/**salary**", "/c/a**", "**/x**y", "/c/***"])
def test_i3_misplaced_double_star_is_rejected(entry):
    with pytest.raises(ConfigError, match=r"\*\*"):
        parse_files(entry)


@pytest.mark.parametrize(
    "entry,path",
    [
        ("/c//hr/*", "/c/hr/a"),
        ("/c/./hr/*.md", "/c/hr/a.md"),
        ("//c/hr/*", "/c/hr/a"),
        ("**//hr", "/x/hr/a"),
        ("**/./hr", "/x/hr/a"),
    ],
)
def test_i3_empty_and_dot_segments_are_dropped(entry, path):
    assert parse_files(entry).is_private(path)


def test_m1_leading_slashes_in_the_checked_path_collapse():
    assert parse_files("/c/hr").is_private("//c/hr/a.md")
    assert parse_files("/c/hr").is_private("///c//hr/./a.md")


@pytest.mark.parametrize(
    "entry", ["/c/a\nb", "/c/a\x00b", "/c/a\x07b", "/c/a\u2028b", "/c/a\ud800b"]
)
def test_m2_control_characters_are_rejected(entry):
    with pytest.raises(ConfigError):
        PrivateRules.parse(yaml.safe_dump({"private": {"files": [entry]}}, allow_unicode=True))
    with pytest.raises(ConfigError):
        PrivateRules.parse('private: {files: ["/c/a\\0b"]}')


@pytest.mark.parametrize(
    "body",
    [
        {"files": {"entry": "/a"}, "drive": []},
        {"files": [{"entry": "/a", "literals": "/a", "patterns": []}], "drive": []},
        {"files": [{"entry": "/a", "literals": ["/a"], "patterns": []}], "drive": "x"},
        {"files": [{"entry": "/a", "literals": ["/a"], "patterns": []}], "drive": [1]},
        {"files": [{"entry": "/a", "literals": ["/a"], "patterns": []}], "drive": [""]},
        {"files": [{"entry": "a", "literals": ["/a"], "patterns": []}], "drive": []},
        {"files": [{"entry": "/a", "literals": ["a"], "patterns": []}], "drive": []},
        {"files": [{"entry": "/A", "literals": ["/A"], "patterns": []}], "drive": []},
        {"files": [{"entry": "/a/../b", "literals": ["/b"], "patterns": []}], "drive": []},
        {"files": [{"entry": "/a*", "literals": [], "patterns": "x"}], "drive": []},
        {"files": [{"entry": "/a*", "literals": [], "patterns": [{"prefix": "/a"}]}], "drive": []},
        {
            "files": [
                {"entry": "/a*", "literals": [], "patterns": [{"prefix": "a", "rest": "/*"}]}
            ],
            "drive": [],
        },
        {
            "files": [{"entry": "/a*", "literals": [], "patterns": [{"prefix": "", "rest": "*"}]}],
            "drive": [],
        },
        {
            "files": [
                {"entry": "/a*", "literals": ["/a"], "patterns": [{"prefix": "", "rest": "/a*"}]}
            ],
            "drive": [],
        },
        {"files": "x", "drive": []},
        [],
    ],
)
def test_m3_from_json_rejects_malformed_bodies(body):
    with pytest.raises(ConfigError):
        PrivateRules.from_json(body)


def test_m4_example_documents_quotes_and_question_mark():
    text = (Path(__file__).resolve().parents[2] / "config" / "private.yaml.example").read_text()
    assert "quote" in text.lower() and "#" in text
    assert "?" in text and "ß" in text


def test_m5_macos_data_volume_prefix_is_equivalent():
    assert parse_files("/Users/x/hr").is_private("/System/Volumes/Data/Users/x/hr/a.md")
    assert parse_files("/System/Volumes/Data/Users/x/hr").is_private("/Users/x/hr/a.md")
    assert parse_files("/System/Volumes/Data/Users/x/*.md").is_private("/Users/x/a.md")
    assert parse_files("/Users/x/*.md").is_private("/System/Volumes/Data/Users/x/a.md")
    assert not parse_files("/Users/x/hr").is_private("/System/Volumes/Data/Users/y/hr/a.md")
    assert not parse_files("/Users/x/hr").is_private("/System/Volumes/Database/Users/x/hr/a.md")


# ---- fix round 2 ----

SAMPLES = [
    "/",
    "/a",
    "/hr",
    "/hr/a.md",
    "/x/hr/a.md",
    "/a/b/c.md",
    "/c/a.md",
    "/salary.xlsx",
    "/A/[b]/c",
    "/x/[b]/c",
    "/System/Volumes/Data/a/b",
    "/Users/x/a",
    "rel/a.md",
    "/c/../d",
]


def _agree(entry, extra=()):
    r = parse_files(entry)
    again = PrivateRules.from_json(json.loads(json.dumps(r.to_json())))
    for p in [*SAMPLES, *extra]:
        assert again.is_private(p) is r.is_private(p), (entry, p)
    assert again.to_json() == r.to_json()
    assert again.unmatched(SAMPLES) == r.unmatched(SAMPLES)


@pytest.mark.parametrize(
    "entry",
    ["/", "/**", "**/", "**/.", "**//", "/*", "**/x", "**/hr", "/hr", "/c/[b]", "/A/[b]/*", "/*/c"],
)
def test_b1_every_accepted_entry_round_trips(entry):
    _agree(entry)


def test_b1_everything_private_survives_storage():
    r = parse_files("/**")
    again = PrivateRules.from_json(r.to_json())
    assert again.is_private("/any/where.md")


def test_b1_symlink_pattern_round_trips(tmp_path):
    real = tmp_path / "real"
    (real / "[b]").mkdir(parents=True)
    link = tmp_path / "link"
    link.symlink_to(real)
    _agree(f"{link}/*.md", [str(real / "a.md"), str(link / "a.md")])
    _agree(f"{link}/[b]", [str(real / "[b]" / "a.md")])
    _agree(str(link), [str(real / "a.md")])


_SEGMENTS = ["", ".", "**", "*", "?", "a", "A", "hr", "[b]", "x*y", "*.md", "Zaz\u0307"]


@settings(max_examples=300, deadline=None)
@given(
    start=st.sampled_from(["/", "**/", "//", "~/", "", "/System/Volumes/Data/"]),
    segments=st.lists(st.sampled_from(_SEGMENTS), max_size=5),
    slash=st.sampled_from(["", "/"]),
)
def test_b1_any_accepted_entry_reloads_and_agrees(start, segments, slash):
    entry = start + "/".join(segments) + slash
    try:
        parse_files(entry)
    except ConfigError:
        return
    _agree(entry, [os.path.expanduser("~") + "/a/b.md"])


@pytest.mark.parametrize("path", ["rel/a.md", "/c/../d", "", "/c/a\nb", "/c/a\x00b", "x"])
def test_b2_ambiguous_paths_are_private_with_no_rules(path):
    assert rules().is_private(path)
    assert rules("/zzz").is_private(path)


@pytest.mark.parametrize(
    "entry,path",
    [
        ("/System", "/System/Volumes/Data/Users/x/a.md"),
        ("/System/Volumes", "/System/Volumes/Data/Users/x/a.md"),
        ("/System/**", "/System/Volumes/Data/Users/x/a.md"),
        ("/Users/x", "/system/volumes/DATA/Users/x/a.md"),
        ("/System/Volumes/Data/Users/x", "/SYSTEM/VOLUMES/data/users/X/a.md"),
        ("/system/volumes/data/Users/x/*.md", "/Users/x/a.md"),
    ],
)
def test_b3_data_volume_is_case_insensitive_and_keeps_rules_above_it(entry, path):
    assert parse_files(entry).is_private(path)


def _body(**over):
    rule = {"entry": "/c/hr", "literals": ["/c/hr"], "patterns": []}
    rule.update(over)
    return {"files": [rule], "drive": []}


def _pbody(**over):
    rule = {"entry": "/c/*", "literals": [], "patterns": [{"prefix": "/c", "rest": "/*"}]}
    rule.update(over)
    return {"files": [rule], "drive": []}


@pytest.mark.parametrize(
    "body",
    [
        _body(literals=["/c/hr/"]),
        _body(literals=["/c//hr"]),
        _body(literals=["/c/./hr"]),
        _body(literals=["/System/Volumes/Data/c/hr"]),
        _body(literals=["/c/hr/", "/c/hr"]),
        _pbody(patterns=[{"prefix": "/c/", "rest": "/*"}]),
        _pbody(patterns=[{"prefix": "/c//d", "rest": "/*"}]),
        _pbody(patterns=[{"prefix": "/c", "rest": "//*"}]),
        _pbody(patterns=[{"prefix": "/c", "rest": "/./*"}]),
        _pbody(patterns=[{"prefix": "/c", "rest": "/*/"}]),
        _pbody(patterns=[{"prefix": "/", "rest": "/*"}]),
    ],
)
def test_b4_from_json_rejects_unclean_forms(body):
    with pytest.raises(ConfigError):
        PrivateRules.from_json(body)


def test_b4_example_explains_links():
    text = (Path(__file__).resolve().parents[2] / "config" / "private.yaml.example").read_text()
    assert "link" in text.lower()
