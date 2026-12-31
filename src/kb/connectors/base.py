"""What a connector provides: a listing of items, and the bytes of one item."""

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol


@dataclass(frozen=True)
class Item:
    source_id: str  # stable identity within the connection
    filename: str
    link: str
    modified_at: datetime
    fingerprint: str  # changes whenever the content may have changed
    access: list[str]  # principals such as "group:finance"; empty means nobody


@dataclass(frozen=True)
class Listing:
    items: list[Item]
    unreadable: list[str]  # source_id prefixes whose contents are unknown, not deleted
    private_count: int  # a count only, never names


class Connector(Protocol):
    name: str

    def list_items(self) -> Listing: ...

    def fetch(self, source_id: str) -> bytes: ...


# Messages of these errors may be logged, so they never contain paths or names.


class RetryLater(Exception):
    """The source is unavailable for now; nothing can be concluded about its items."""


class ReconnectNeeded(Exception):
    """The source refuses the connection until the owner signs in again."""


class ItemUnreadable(Exception):
    """The item exists but may not be read."""


class ItemGone(Exception):
    """The item no longer exists in the source."""


class ItemPrivate(Exception):
    """The item is private or always excluded, and was not opened."""
