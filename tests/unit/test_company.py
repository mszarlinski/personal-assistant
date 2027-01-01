import os
import unicodedata
from pathlib import Path

import pytest
import yaml

from kb.access.company import Company
from kb.access.paths import ConfigError

USERS = {
    "ana": {"email": "ana@example.com", "groups": ["everyone", "finance"]},
    "bruno": {"email": "bruno@example.com", "groups": ["everyone"]},
}


def parse(tmp_path, users=None, files=None, access=None, **top):
    """Parse a company file; `files` replaces the connection list."""
    (tmp_path / "root").mkdir(exist_ok=True)
    if files is None:
        files = [{"name": "docs", "root": "root", "access": access or {".": ["everyone"]}}]
    doc = {"users": USERS if users is None else users, "connections": {"files": files}} | top
    return Company.parse(yaml.safe_dump(doc), tmp_path)


def rejects(tmp_path, match, **kw):
    with pytest.raises(ConfigError, match=match):
        parse(tmp_path, **kw)


@pytest.fixture
def sample(tmp_path):
    return parse(tmp_path, access={".": ["everyone"], "finance": ["finance"]})


def test_most_specific_folder_wins(sample):
    c = sample.connections[0]
    assert c.access_for(f"{c.root}/a.md") == ["group:everyone"]
    assert c.access_for(f"{c.root}/Finance/deep/b.md") == ["group:finance"]
    assert c.access_for(f"{c.root}/finance-tips/b.md") == ["group:everyone"]


def test_unmapped_folder_is_visible_to_nobody(tmp_path):
    c = parse(tmp_path, access={"finance": ["finance"]}).connections[0]
    assert c.access_for(f"{c.root}/a.md") == []


def test_paths_outside_the_root_or_ambiguous_get_nothing(sample):
    c = sample.connections[0]
    assert c.access_for(f"{c.root}-other/a.md") == []
    assert c.access_for("/elsewhere/a.md") == []
    assert c.access_for("a.md") == []
    assert c.access_for(f"{c.root}/finance/../a.md") == []


def test_principals_are_sorted(tmp_path):
    c = parse(tmp_path, access={".": ["finance", "everyone"]}).connections[0]
    assert c.access_for(f"{c.root}/a.md") == ["group:everyone", "group:finance"]


def test_root_is_resolved_through_symlinks(tmp_path):
    (tmp_path / "real").mkdir()
    os.symlink(tmp_path / "real", tmp_path / "link")
    files = [{"name": "docs", "root": "link", "access": {".": ["everyone"]}}]
    c = parse(tmp_path, files=files).connections[0]
    assert c.root == os.path.realpath(tmp_path / "real")


def test_json_round_trip(sample):
    again = Company.from_json(sample.to_json())
    assert again == sample


@pytest.mark.parametrize(
    ("mutate", "match"),
    [
        (lambda b: b.update(extra=1), "extra"),
        (lambda b: b["connections"]["files"][0].update(extra=1), "extra"),
        (lambda b: b["users"]["ana"].update(email=""), "ana"),
        (lambda b: b["connections"]["files"][0].update(root="relative"), "docs"),
        (lambda b: b["connections"]["files"][0].update(root="/a/../b"), "docs"),
        (lambda b: b["connections"]["files"][0]["access"].update({"../x": ["everyone"]}), "../x"),
        (lambda b: b.update(users=[]), "users"),
        (lambda b: b["connections"].update(files={}), "files"),
    ],
)
def test_from_json_rejects_malformed_bodies(sample, mutate, match):
    body = sample.to_json()
    mutate(body)
    with pytest.raises(ConfigError, match=match):
        Company.from_json(body)


def test_from_json_rejects_a_non_mapping():
    with pytest.raises(ConfigError):
        Company.from_json("nope")


def test_from_json_does_not_touch_the_filesystem(sample, monkeypatch):
    body = sample.to_json()
    body["connections"]["files"][0]["root"] = "/does/not/exist"
    monkeypatch.setattr(os.path, "realpath", None)
    monkeypatch.setattr(os.path, "isdir", None)
    assert Company.from_json(body).connections[0].root == "/does/not/exist"


@pytest.mark.parametrize(
    ("kw", "match"),
    [
        ({"extra": 1}, "extra"),
        ({"users": {"Ana": USERS["ana"]}}, "Ana"),
        ({"users": {"ana": {"email": "a@x.org", "groups": ["Fin"]}}}, "Fin"),
        ({"users": {"ana": {"email": "  ", "groups": []}}}, "ana"),
        ({"users": {"ana": {"email": "a@x.org"}}}, "groups"),
        ({"users": {"ana": {"email": "a@x.org", "groups": [], "x": 1}}}, "ana"),
        (
            {
                "users": {
                    "a": {"email": "A@X.org", "groups": []},
                    "b": {"email": "a@x.ORG", "groups": []},
                }
            },
            "share an email",
        ),
        ({"access": {"/etc": ["everyone"]}}, "outside"),
        ({"access": {"finance/**": ["finance"]}}, "already covers everything beneath"),
        ({"access": {"finance/*": ["finance"]}}, "'finance/\\*'"),
        ({"access": {"fin?nce": ["finance"]}}, "fin\\?nce"),
        ({"access": {"finance ": ["finance"]}}, "spaces"),
        ({"access": {" finance": ["finance"]}}, "spaces"),
        ({"access": {"fin\x07ance": ["finance"]}}, "control"),
        ({"access": {"a": ["fin\x00"]}}, "must match"),
        ({"users": {"ana": {"email": "a\x00@x.org", "groups": []}}}, "control"),
        ({"files": [{"name": "d", "root": "ro\x00ot", "access": {}}]}, "control"),
        ({"access": {"..": ["everyone"]}}, "outside"),
        ({"access": {"../x": ["everyone"]}}, "outside"),
        ({"access": {"a": ["everyone"], "A/": ["everyone"]}}, "twice"),
        ({"access": {"a": "everyone"}}, "must be a list"),
        ({"files": [{"name": "Docs", "root": "root", "access": {}}]}, "Docs"),
        ({"files": [{"name": "d", "root": "missing", "access": {}}]}, "missing"),
        ({"files": [{"name": "d", "root": "root"}]}, "access"),
        ({"files": [{"name": "d", "root": "root", "access": {}, "x": 1}]}, "x"),
    ],
)
def test_rejects(tmp_path, kw, match):
    rejects(tmp_path, match, **kw)


def test_rejects_non_mapping_and_bad_yaml(tmp_path):
    for text in ["", "[]", "users: [", "users: {}\nusers: {}"]:
        with pytest.raises(ConfigError):
            Company.parse(text, tmp_path)


def test_rejects_duplicate_connection_names(tmp_path):
    (tmp_path / "other").mkdir()
    files = [
        {"name": "d", "root": "root", "access": {}},
        {"name": "d", "root": "other", "access": {}},
    ]
    rejects(tmp_path, "'d'", files=files)


def test_rejects_overlapping_roots(tmp_path):
    (tmp_path / "root" / "inner").mkdir(parents=True)
    os.symlink(tmp_path / "root", tmp_path / "alias")
    for other in ("root/inner", "root", "alias"):
        files = [
            {"name": "a", "root": "root", "access": {}},
            {"name": "b", "root": other, "access": {}},
        ]
        rejects(tmp_path, "overlap", files=files)


def test_sibling_roots_with_a_shared_prefix_do_not_overlap(tmp_path):
    (tmp_path / "rootx").mkdir()
    files = [
        {"name": "a", "root": "root", "access": {}},
        {"name": "b", "root": "rootx", "access": {}},
    ]
    assert len(parse(tmp_path, files=files).connections) == 2


def test_rejects_access_folder_that_is_the_same_after_casing(tmp_path):
    rejects(tmp_path, "twice", access={"Fin": ["everyone"], "fin": ["everyone"]})


def test_example_file_parses(tmp_path):
    example = Path(__file__).resolve().parents[2] / "config" / "company.yaml.example"
    (tmp_path / "config").mkdir()
    (tmp_path / "sample").mkdir()
    company = Company.parse(example.read_text(), tmp_path / "config")
    assert sorted(company.users) == ["ana", "bruno"]
    assert company.connections[0].root == os.path.realpath(tmp_path / "sample")
    assert company.connections[0].access == {".": ["everyone"], "finance": ["finance"]}


def test_group_without_members_is_applied_with_a_warning(tmp_path):
    users = {"ana": {"email": "ana@example.com", "groups": ["everyone"]}}
    c = parse(tmp_path, users=users, access={".": ["everyone"], "finance": ["finance"]})
    assert c.connections[0].access["finance"] == ["finance"]
    assert any("finance" in w and "no members" in w for w in c.warnings)


def test_missing_access_folder_gets_a_warning_naming_it(tmp_path):
    (tmp_path / "root" / "finance").mkdir(parents=True)
    c = parse(tmp_path, access={".": ["everyone"], "finance": ["finance"], "fnance": ["finance"]})
    assert [w for w in c.warnings if "fnance" in w and "does not exist" in w]
    assert not [w for w in c.warnings if "'finance'" in w and "does not exist" in w]


def test_warnings_are_not_stored(tmp_path):
    c = parse(tmp_path, access={"nope": ["everyone"]})
    assert c.warnings and "warnings" not in c.to_json()
    assert Company.from_json(c.to_json()).warnings == []


def test_roots_written_through_the_data_volume_overlap(tmp_path):
    files = [
        {"name": "a", "root": "root", "access": {}},
        {"name": "b", "root": "/System/Volumes/Data" + str(tmp_path / "root" / "x"), "access": {}},
    ]
    (tmp_path / "root" / "x").mkdir(parents=True)
    if os.path.isdir("/System/Volumes/Data"):
        rejects(tmp_path, "overlap", files=files)


def test_empty_group_warning_says_nobody_sees_the_folder_only_if_that_is_true(tmp_path):
    (tmp_path / "docs").mkdir()
    text = (
        "users:\n  ana: {email: a@example.com, groups: [staff]}\n"
        "connections:\n  files:\n    - {name: d, root: docs, access: {'.': %s}}\n"
    )
    shared = Company.parse(text % "[staff, typo]", tmp_path).warnings
    assert shared == ["group 'typo' named by folder '.' of 'd' has no members"]
    alone = Company.parse(text % "[typo]", tmp_path).warnings
    assert alone == [
        "group 'typo' named by folder '.' of 'd' has no members: nobody sees the folder"
    ]


@pytest.mark.parametrize("folder", ["money", "money/2026", "elsewhere", "gone"])
def test_rejects_an_access_folder_that_leads_through_a_link(tmp_path, folder):
    """Files are listed by their real path, so such a mapping would never apply to them."""
    (tmp_path / "root" / "finance" / "2026").mkdir(parents=True)
    (tmp_path / "outside").mkdir()
    os.symlink("finance", tmp_path / "root" / "money")
    os.symlink(tmp_path / "outside", tmp_path / "root" / "elsewhere")
    os.symlink("nowhere", tmp_path / "root" / "gone")
    access = {".": ["everyone"], folder: ["finance"]}
    rejects(tmp_path, f"'{folder}'.*link.*real folder", access=access)


def test_a_real_access_folder_may_be_written_in_another_case_or_accent_form(tmp_path):
    (tmp_path / "root" / "Zażółć").mkdir(parents=True)
    for folder in ("Zażółć", "ZAŻÓŁĆ", unicodedata.normalize("NFD", "zażółć")):
        c = parse(tmp_path, access={folder: ["finance"]}).connections[0]
        assert c.access_for(f"{c.root}/Zażółć/a.md") == ["group:finance"]


def test_an_access_folder_below_a_linked_root_is_accepted(tmp_path):
    (tmp_path / "real" / "finance").mkdir(parents=True)
    os.symlink(tmp_path / "real", tmp_path / "link")
    files = [{"name": "docs", "root": "link", "access": {"finance": ["finance"]}}]
    assert parse(tmp_path, files=files).warnings == []
