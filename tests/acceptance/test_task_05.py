"""Acceptance tests for Task 5: connector interface and filesystem connector."""

import builtins
import json
import os

import pytest
from unit.connector_contract import ConnectorContract
from unit.test_memory_connector import MemoryConnector

from kb.access.company import FileConnection
from kb.access.private_rules import PrivateRules
from kb.connectors.base import ItemGone, ItemPrivate, RetryLater
from kb.connectors.filesystem import FilesystemConnector


@pytest.fixture
def root(tmp_path):
    folder = tmp_path.resolve() / "docs"
    (folder / "hr").mkdir(parents=True)
    (folder / "hr" / "pay.md").write_bytes(b"secret")
    (folder / "a.md").write_bytes(b"# A")
    return folder


def connector(root, private=()):
    rules = PrivateRules.parse(json.dumps({"private": {"files": list(private)}}))
    return FilesystemConnector(FileConnection("docs", str(root), {".": ["staff"]}), rules)


def listed(c):
    return [i.source_id for i in c.list_items().items]


def test_AT_5_1_a_private_file_is_never_opened(root, monkeypatch):
    """Checked before reading: connectors apply the rules before fetching content."""
    opened = []

    def spy(real):
        def wrapper(path, *args, **kwargs):
            opened.append(str(path))
            return real(path, *args, **kwargs)

        return wrapper

    monkeypatch.setattr(os, "open", spy(os.open))
    monkeypatch.setattr(builtins, "open", spy(builtins.open))
    for rule in ("**/hr", str(root / "hr" / "pay.md"), "**/pay.*"):
        c = connector(root, [rule])
        listing = c.list_items()
        assert [i.source_id for i in listing.items] == [str(root / "a.md")]
        assert listing.private_count == 1
        with pytest.raises(ItemPrivate):
            c.fetch(str(root / "hr" / "pay.md"))
        assert c.fetch(str(root / "a.md")) == b"# A"
    assert any("a.md" in p for p in opened), "the spy saw no file being opened"
    assert not any("pay.md" in p for p in opened)


def test_AT_5_2_an_unavailable_root_is_an_error_never_an_empty_listing(root):
    """Filesystem: a missing or unreadable root is a connection error, never an empty folder."""
    c = connector(root)
    root.chmod(0)
    try:
        with pytest.raises(RetryLater):
            c.list_items()
    finally:
        root.chmod(0o700)
    root.rename(root.with_name("unmounted"))
    with pytest.raises(RetryLater):
        c.list_items()


def test_AT_5_3_symlinks_cannot_expose_a_private_file(root):
    """Aliases: symlinks are never followed, so they can't expose a private target."""
    (root / "alias.md").symlink_to(root / "hr" / "pay.md")
    (root / "folder").symlink_to(root / "hr")
    (root / "later.md").write_bytes(b"public for now")
    c = connector(root, ["**/hr"])
    assert listed(c) == [str(root / "a.md"), str(root / "later.md")]

    (root / "later.md").unlink()
    (root / "later.md").symlink_to(root / "hr" / "pay.md")
    for alias in ("alias.md", "folder/pay.md", "later.md"):
        with pytest.raises(ItemGone):
            c.fetch(str(root / alias))
    assert listed(c) == [str(root / "a.md")]


@pytest.mark.parametrize(
    "check",
    [
        "test_listing_twice_gives_equal_results",
        "test_every_listed_item_can_be_fetched",
        "test_private_items_are_counted_but_not_listed",
        "test_fetching_a_private_item_raises_item_private",
        "test_fetching_a_missing_item_raises_item_gone",
        "test_changed_content_changes_the_fingerprint",
        "test_every_item_has_an_access_list_link_and_time",
    ],
)
def test_AT_5_4_a_second_unrelated_connector_passes_the_same_contract(check):
    """Goal 5: a new connector passes a shared contract test suite with no core changes."""

    class Memory(ConnectorContract):
        def make(self, files, private):
            return MemoryConnector(files, private)

    getattr(Memory(), check)()
