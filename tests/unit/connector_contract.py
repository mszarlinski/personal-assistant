"""What every connector must do. Subclass ConnectorContract and provide `make`."""

import pytest

from kb.connectors.base import Connector, ItemGone, ItemPrivate


FILES = {"a.md": b"# A", "team/b.txt": b"plan", "hr/pay.md": b"secret"}


class ConnectorContract:
    def make(self, files: dict[str, bytes], private: list[str]) -> Connector:
        """A connector over exactly these files, replacing any from an earlier call.

        `private` names files or folders. The same file name must keep the same source ID, and
        every file must be visible to at least one group.
        """
        raise NotImplementedError

    def ids(self, files: dict[str, bytes]) -> dict[str, str]:
        """Source ID of each file, by its last name, when nothing is private."""
        return {i.filename: i.source_id for i in self.make(files, []).list_items().items}

    def test_listing_twice_gives_equal_results(self):
        connector = self.make(FILES, ["hr/pay.md"])
        first = connector.list_items()
        assert first == connector.list_items()
        assert len({i.source_id for i in first.items}) == len(first.items) == 2
        assert first.unreadable == []

    def test_every_listed_item_can_be_fetched(self):
        connector = self.make(FILES, [])
        items = connector.list_items().items
        fetched = {i.filename: connector.fetch(i.source_id) for i in items}
        assert fetched == {"a.md": b"# A", "b.txt": b"plan", "pay.md": b"secret"}

    def test_private_items_are_counted_but_not_listed(self):
        listing = self.make(FILES, ["hr/pay.md"]).list_items()
        assert sorted(i.filename for i in listing.items) == ["a.md", "b.txt"]
        assert listing.private_count == 1
        assert "pay.md" not in repr(listing)

    def test_fetching_a_private_item_raises_item_private(self):
        private_id = self.ids(FILES)["pay.md"]
        with pytest.raises(ItemPrivate):
            self.make(FILES, ["hr/pay.md"]).fetch(private_id)

    def test_fetching_a_missing_item_raises_item_gone(self):
        missing_id = self.ids(FILES)["b.txt"]
        with pytest.raises(ItemGone):
            self.make({"a.md": b"# A"}, []).fetch(missing_id)

    def test_changed_content_changes_the_fingerprint(self):
        [before] = self.make({"a.md": b"one"}, []).list_items().items
        [after] = self.make({"a.md": b"two"}, []).list_items().items
        assert before.source_id == after.source_id
        assert before.fingerprint != after.fingerprint

    def test_every_item_has_an_access_list_link_and_time(self):
        connector = self.make(FILES, [])
        assert connector.name
        for item in connector.list_items().items:
            assert item.access
            assert all(a.startswith(("group:", "user:")) for a in item.access)
            assert item.link
            assert item.modified_at.tzinfo is not None
