"""Lists and reads the files of one local folder. Symlinks are never followed."""

import errno
import os
import stat
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from kb.company import FileConnection
from kb.connectors.base import (
    Item,
    ItemGone,
    ItemPrivate,
    ItemUnreadable,
    Listing,
    RetryLater,
)
from kb.content import MAX_BYTES
from kb.private_rules import PrivateRules, is_builtin_excluded

_GONE = (errno.ENOENT, errno.ENOTDIR, errno.ELOOP)  # ELOOP: O_NOFOLLOW met a symlink


class FilesystemConnector:
    def __init__(self, connection: FileConnection, rules: PrivateRules):
        self.name = connection.name
        self._connection = connection
        self._rules = rules

    def list_items(self) -> Listing:
        root = self._real_root()
        if self._rules.is_private(root):
            return Listing([], [], 1)
        identity = _root_identity(root)
        items, unreadable, private_count = [], [], 0
        folders = [root]
        while folders:
            folder = folders.pop()
            try:
                with _opened(folder, os.O_DIRECTORY) as fd:
                    for name, on_disk in _names(fd).items():
                        path = os.path.join(folder, on_disk)
                        if is_builtin_excluded(name):
                            continue
                        if self._rules.is_private(path):
                            private_count += 1
                            continue
                        try:
                            st = os.stat(on_disk, dir_fd=fd, follow_symlinks=False)
                        except FileNotFoundError:
                            continue
                        except OSError:
                            unreadable.append(_nfc(path))
                            continue
                        if stat.S_ISDIR(st.st_mode):
                            folders.append(path)
                        elif stat.S_ISREG(st.st_mode):
                            items.append(self._item(path, name, st))
            except OSError as e:
                if folder == root:
                    raise RetryLater("the root folder could not be read") from None
                if not isinstance(e, FileNotFoundError):
                    unreadable.append(_nfc(folder))
        # If the disk went away during the scan, "not found" says nothing about the files.
        if _root_identity(root) != identity:
            raise RetryLater("the root folder changed during the scan")
        return Listing(sorted(items, key=lambda i: i.source_id), sorted(unreadable), private_count)

    def fetch(self, source_id: str) -> bytes:
        if self._rules.is_private(source_id):
            raise ItemPrivate("the item is private")
        root = self._real_root()
        prefix = _nfc(root).rstrip("/") + "/"
        if not source_id.startswith(prefix):
            raise ItemGone("the item is outside the root folder")
        relative = source_id.removeprefix(prefix)
        if is_builtin_excluded(relative):
            raise ItemPrivate("the item is always excluded")
        identity = _root_identity(root)
        try:
            return _read(_find(root, relative))
        except OSError as e:
            if _root_identity(root) != identity:
                raise RetryLater("the root folder changed during the read") from None
            if e.errno in _GONE:
                raise ItemGone("the item does not exist") from None
            if isinstance(e, PermissionError):
                raise ItemUnreadable("permission denied") from None
            raise RetryLater("the item could not be read") from None

    def _real_root(self) -> str:
        try:
            return os.path.realpath(self._connection.root, strict=True)
        except OSError:
            raise RetryLater("the root folder is not available") from None

    def _item(self, path: str, filename: str, st: os.stat_result) -> Item:
        return Item(
            source_id=_nfc(path),
            filename=filename,
            link=Path(path).as_uri(),
            modified_at=datetime.fromtimestamp(st.st_mtime, UTC),
            fingerprint=f"{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}",
            access=self._connection.access_for(path),
        )


def _nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def _root_identity(root: str) -> tuple[int, int]:
    """Device and inode of the root folder, or RetryLater if it can't be opened and entered."""
    try:
        with _opened(root, os.O_DIRECTORY) as fd:
            st = os.stat(".", dir_fd=fd)  # fails without search permission, unlike fstat
            return st.st_dev, st.st_ino
    except OSError:
        raise RetryLater("the root folder is not available") from None


@contextmanager
def _opened(path: str, flags: int = 0) -> Iterator[int]:
    """Open a real path and confirm it still leads, without symlinks, to what was opened."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | flags)
    try:
        if os.path.realpath(path, strict=True) != path:
            raise FileNotFoundError(errno.ENOENT, "a parent folder became a symlink")
        if not os.path.samestat(os.fstat(fd), os.lstat(path)):
            raise OSError("replaced while being opened")
        yield fd
    finally:
        os.close(fd)


def _names(fd: int) -> dict[str, str]:
    """NFC name -> name on disk for each entry of an open folder, without non-UTF-8 names."""
    names = {}
    for name in sorted(os.listdir(fd)):
        try:
            name.encode()
        except UnicodeEncodeError:
            continue
        names.setdefault(_nfc(name), name)
    return names


def _find(root: str, relative: str) -> str:
    """The path on disk of a listed name.

    Each part must be spelled as in its folder's listing, so an alias that only the filesystem
    treats as equal can't slip past the private rules, which were checked on this spelling.
    """
    path = root
    for name in relative.split("/"):
        with _opened(path, os.O_DIRECTORY) as fd:
            on_disk = _names(fd).get(name)
        if on_disk is None:
            raise FileNotFoundError(errno.ENOENT, "not in the folder's listing")
        path = os.path.join(path, on_disk)
    return path


def _read(path: str) -> bytes:
    if not stat.S_ISREG(os.lstat(path).st_mode):  # opening a device or pipe can have effects
        raise ItemGone("the item is not a regular file")
    with _opened(path) as fd:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ItemGone("the item is not a regular file")
        with os.fdopen(fd, "rb", closefd=False) as file:
            return file.read(MAX_BYTES + 1)
