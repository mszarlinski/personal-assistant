import pytest

from kb.access.paths import ConfigError, load_yaml


def test_load_yaml_reads_plain_documents():
    assert load_yaml("a: [1, 2]\nb: {c: x}") == {"a": [1, 2], "b": {"c": "x"}}
    assert load_yaml("") is None


@pytest.mark.parametrize(
    "text,key",
    [
        ("files: [a]\nfiles: [b]", "files"),
        ("private: {files: []}\nprivate: {files: []}", "private"),
        ("private:\n  files: []\n  files: [/x]", "files"),
        ("a: [{k: 1, k: 2}]", "k"),
    ],
)
def test_load_yaml_rejects_duplicate_keys_at_any_level(text, key):
    with pytest.raises(ConfigError, match=key):
        load_yaml(text)


@pytest.mark.parametrize(
    "text",
    [
        "a: [",
        "d: 2025-13-45",
        "a: 1\n---\nb: 2",
        "a: \x00",
        "a: !!python/name:os.system",
        "{[1]: 2}",
    ],
)
def test_load_yaml_turns_every_error_into_config_error(text):
    with pytest.raises(ConfigError):
        load_yaml(text)
