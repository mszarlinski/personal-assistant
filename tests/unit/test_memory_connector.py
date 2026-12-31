"""A connector with nothing in common with the filesystem one passes the same contract."""

import hashlib
from datetime import UTC, datetime

from unit.connector_contract import ConnectorContract

from kb.connectors.base import Item, ItemGone, ItemPrivate, Listing


class MemoryConnector:
    name = "memory"

    def __init__(self, files: dict[str, bytes], private: list[str]):
        self._files = files
        self._private = private

    def _is_private(self, source_id: str) -> bool:
        return any(source_id == p or source_id.startswith(p + "/") for p in self._private)

    def list_items(self) -> Listing:
        items = [
            Item(
                source_id=source_id,
                filename=source_id.rpartition("/")[2],
                link=f"memory:{source_id}",
                modified_at=datetime(2026, 1, 1, tzinfo=UTC),
                fingerprint=hashlib.sha256(data).hexdigest(),
                access=["group:staff"],
            )
            for source_id, data in sorted(self._files.items())
            if not self._is_private(source_id)
        ]
        return Listing(items, [], len(self._files) - len(items))

    def fetch(self, source_id: str) -> bytes:
        if self._is_private(source_id):
            raise ItemPrivate
        if source_id not in self._files:
            raise ItemGone
        return self._files[source_id]


class TestMemoryConnector(ConnectorContract):
    def make(self, files, private):
        return MemoryConnector(files, private)
