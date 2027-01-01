"""Acceptance tests for Task 2: private rules."""

import os

import pytest
import yaml
from kb.access.paths import ConfigError
from kb.access.private_rules import PrivateRules


def make(*files):
    return PrivateRules.parse(yaml.safe_dump({"private": {"files": list(files)}}))


def test_AT_2_1_everything_beneath_a_private_folder_is_private():
    """Private always wins: everything beneath a private folder is private, at any depth."""
    r = make("/corp/hr")
    assert r.is_private("/corp/hr/a.md")
    assert r.is_private("/corp/hr/x/y/z/deep.md")
    assert not r.is_private("/corp/hr-public/a.md")


def test_AT_2_2_case_and_unicode_forms_are_treated_alike():
    """Matching: /HR/ and /hr/, and composed and decomposed accents, are treated alike."""
    assert make("/corp/HR").is_private("/corp/hr/a.md")
    assert make("/corp/hr").is_private("/corp/HR/a.md")
    decomposed = "/corp/Zaz\u0307o\u0301\u0142c\u0301"
    composed = "/corp/Za\u017c\u00f3\u0142\u0107"
    assert make(decomposed).is_private(composed + "/a.md")
    assert make(composed).is_private(decomposed + "/a.md")


def test_AT_2_3_rule_through_a_symlink_protects_the_real_file(tmp_path):
    """Aliases: a rule written through a symlink protects the real file."""
    real = tmp_path / "real"
    real.mkdir()
    (real / "secret.md").write_text("x")
    link = tmp_path / "link"
    os.symlink(real, link)
    assert make(str(link)).is_private(str(real / "secret.md"))


@pytest.mark.parametrize(
    "text",
    [
        "",
        "private: {}",
        "private: {files: hr}",
        "private: {files: [hr/]}",
        "private: {files: [], fils: []}",
        "private: [",
    ],
)
def test_AT_2_4_malformed_file_is_rejected_with_a_reason(text):
    """Invalid rules file: a malformed file is rejected with a reason and yields no rules."""
    with pytest.raises(ConfigError) as e:
        PrivateRules.parse(text)
    assert str(e.value)
