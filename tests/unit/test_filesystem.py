import errno
import json
import os
import shutil
import socket
import unicodedata
from datetime import UTC, datetime
from pathlib import Path

import pytest
from unit.connector_contract import ConnectorContract

from kb.company import FileConnection
from kb.connectors.base import ItemGone, ItemPrivate, ItemUnreadable, RetryLater
from kb.connectors.filesystem import FilesystemConnector
from kb.content import MAX_BYTES
from kb.private_rules import PrivateRules


def make_connector(root, private=(), access=None):
    rules = PrivateRules.parse(json.dumps({"private": {"files": list(private)}}))
    connection = FileConnection("docs", str(root), access or {".": ["staff"]})
    return FilesystemConnector(connection, rules)


class TestContract(ConnectorContract):
    @pytest.fixture(autouse=True)
    def _root(self, tmp_path):
        self.root = tmp_path.resolve() / "docs"

    def make(self, files, private):
        shutil.rmtree(self.root, ignore_errors=True)
        self.root.mkdir()
        for name, data in files.items():
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / name).write_bytes(data)
        return make_connector(self.root, [str(self.root / p) for p in private])


class Tree:
    def __init__(self, root: Path):
        self.root = root
        self._modes = []

    def path_obj(self, name: str) -> Path:
        return self.root / name

    def path(self, name: str) -> str:
        return str(self.root / name)

    def write(self, name: str, data: bytes = b"text") -> str:
        self.path_obj(name).parent.mkdir(parents=True, exist_ok=True)
        self.path_obj(name).write_bytes(data)
        return self.path(name)

    def chmod(self, name: str, mode: int) -> None:
        self._modes.append((self.path_obj(name), self.path_obj(name).stat().st_mode))
        self.path_obj(name).chmod(mode)

    def restore(self) -> None:
        while self._modes:
            path, mode = self._modes.pop()
            path.chmod(mode)

    def connector(self, private=(), access=None) -> FilesystemConnector:
        return make_connector(self.root, private, access)


@pytest.fixture
def tree(tmp_path):
    t = Tree(tmp_path.resolve() / "docs")
    for name in ("a.md", "sub/b.md", "hr/pay.md", "locked/c.md"):
        t.write(name)
    yield t
    t.restore()


def ids(listing):
    return [i.source_id for i in listing.items]


def spy_on_os_open(monkeypatch):
    opened = []
    real = os.open

    def spy(path, *args, **kwargs):
        opened.append(str(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", spy)
    return opened


def after_open(monkeypatch, path, action):
    """Run `action` once, just after `path` is opened."""
    real = os.open
    pending = [action]

    def racing(opened, *args, **kwargs):
        fd = real(opened, *args, **kwargs)
        if opened == path and pending:
            pending.pop()()
        return fd

    monkeypatch.setattr(os, "open", racing)


def fail_open(monkeypatch, path, code):
    real = os.open

    def failing(opened, *args, **kwargs):
        if opened == path:
            raise OSError(code, os.strerror(code), opened)
        return real(opened, *args, **kwargs)

    monkeypatch.setattr(os, "open", failing)


def open_descriptors():
    return len(os.listdir("/dev/fd"))


# Listing


def test_item_fields(tree):
    path = tree.write("team/Q1 plan.md")
    os.utime(path, (1_700_000_000, 1_700_000_000))
    st = os.stat(path)
    connector = tree.connector(access={".": ["staff"], "team": ["leads"]})
    item = next(i for i in connector.list_items().items if i.source_id == path)
    assert connector.name == "docs"
    assert item.filename == "Q1 plan.md"
    assert item.link == Path(path).as_uri()
    assert item.modified_at == datetime.fromtimestamp(1_700_000_000, UTC)
    assert item.fingerprint == f"{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}"
    assert item.access == ["group:leads"]


def test_items_come_in_source_id_order(tree):
    tree.write("a/z.md")
    listed = ids(tree.connector().list_items())
    assert len(listed) == 5
    assert listed == sorted(listed)


def test_decomposed_name_is_listed_as_nfc_and_can_be_fetched(tree):
    tree.write(unicodedata.normalize("NFD", "żółć/café.md"), b"menu")
    connector = tree.connector()
    source_id = tree.path(unicodedata.normalize("NFC", "żółć/café.md"))
    [item] = [i for i in connector.list_items().items if i.source_id == source_id]
    assert item.filename == unicodedata.normalize("NFC", "café.md")
    assert connector.fetch(source_id) == b"menu"


def test_private_file_is_never_opened(tree, monkeypatch):
    opened = spy_on_os_open(monkeypatch)
    c = tree.connector(private=["**/hr"])
    c.list_items()
    with pytest.raises(ItemPrivate):
        c.fetch(tree.path("hr/pay.md"))
    assert tree.path("a.md") not in opened  # a scan never reads content
    assert opened
    assert not any("/hr" in p for p in opened)  # nor is the private folder entered


def test_private_folder_counts_once_even_when_unreadable(tree):
    tree.write("hr/more.md")
    tree.chmod("hr", 0)
    listing = tree.connector(private=["**/hr"]).list_items()
    assert (listing.private_count, listing.unreadable) == (1, [])


def test_private_root_is_not_entered(tree, monkeypatch):
    opened = spy_on_os_open(monkeypatch)
    listing = tree.connector(private=[str(tree.root)]).list_items()
    assert (listing.items, listing.unreadable, listing.private_count) == ([], [], 1)
    assert opened == []


@pytest.mark.parametrize("name", [".env", ".git/config.md", "server.pem", "sub/id_rsa.txt"])
def test_builtin_exclusions_are_absent_uncounted_and_never_fetched(tree, monkeypatch, name):
    path = tree.write(name)
    connector = tree.connector()
    listing = connector.list_items()
    assert path not in ids(listing)
    assert (listing.private_count, listing.unreadable) == (0, [])
    opened = spy_on_os_open(monkeypatch)
    with pytest.raises(ItemPrivate):
        connector.fetch(path)
    assert opened == []


def test_root_beneath_a_hidden_folder_is_still_listed(tmp_path):
    root = tmp_path.resolve() / ".notes"
    root.mkdir()
    (root / "a.md").write_bytes(b"x")
    connector = make_connector(root)
    assert ids(connector.list_items()) == [str(root / "a.md")]
    assert connector.fetch(str(root / "a.md")) == b"x"


def test_symlinks_are_neither_listed_nor_fetched(tree):
    tree.path_obj("file.md").symlink_to(tree.path("a.md"))
    tree.path_obj("folder").symlink_to(tree.path("sub"))
    tree.path_obj("dangling.md").symlink_to(tree.path("nowhere"))
    tree.path_obj("loop").symlink_to(tree.path("loop"))
    connector = tree.connector()
    listing = connector.list_items()
    assert ids(listing) == [tree.path(n) for n in ("a.md", "hr/pay.md", "locked/c.md", "sub/b.md")]
    assert listing.unreadable == []
    for name in ("file.md", "folder", "folder/b.md", "dangling.md", "loop", "loop/x.md"):
        with pytest.raises(ItemGone):
            connector.fetch(tree.path(name))


def test_sockets_and_pipes_are_ignored(tree, monkeypatch):
    os.mkfifo(tree.path("pipe.md"))
    monkeypatch.chdir(tree.root)  # socket paths have a short length limit
    with socket.socket(socket.AF_UNIX) as s:
        s.bind("sock.md")
        connector = tree.connector()
        listing = connector.list_items()
        assert len(listing.items) == 4
        assert listing.unreadable == []
        for name in ("pipe.md", "sock.md"):
            with pytest.raises(ItemGone):
                connector.fetch(tree.path(name))


def test_missing_root_is_an_error_not_an_empty_folder(tree):
    shutil.rmtree(tree.root)
    with pytest.raises(RetryLater):
        tree.connector().list_items()


@pytest.mark.parametrize("mode", [0, 0o400, 0o100])
def test_unreadable_root_is_an_error(tree, mode):
    tree.root.chmod(mode)
    try:
        with pytest.raises(RetryLater):
            tree.connector().list_items()
        with pytest.raises(RetryLater):
            tree.connector().fetch(tree.path("a.md"))
    finally:
        tree.root.chmod(0o700)


def test_root_that_is_a_file_is_an_error(tree):
    with pytest.raises(RetryLater):
        make_connector(tree.path_obj("a.md")).list_items()


def test_root_that_vanishes_during_the_scan_is_an_error(tree, monkeypatch):
    after_open(monkeypatch, tree.path("hr"), lambda: tree.root.rename(tree.root.with_name("away")))
    with pytest.raises(RetryLater):
        tree.connector().list_items()


@pytest.mark.parametrize("swapped", ["docs", "parent"])
def test_root_that_became_a_symlink_is_an_error(tmp_path, monkeypatch, swapped):
    base = tmp_path.resolve()
    root = base / "parent" / "docs"
    (root / "hr").mkdir(parents=True)
    (root / "hr" / "pay.md").write_bytes(b"secret")
    (root / "a.md").write_bytes(b"x")
    rules = PrivateRules.parse(json.dumps({"private": {"files": [str(root / "hr")]}}))
    rules = PrivateRules.from_json(json.loads(json.dumps(rules.to_json())))
    connector = FilesystemConnector(FileConnection("docs", str(root), {".": ["staff"]}), rules)

    old = root if swapped == "docs" else root.parent
    moved = base / "moved"
    old.rename(moved)
    old.symlink_to(moved)
    real_root = root.resolve()
    opened = spy_on_os_open(monkeypatch)
    with pytest.raises(RetryLater):
        connector.list_items()
    for path in (root / "a.md", real_root / "a.md", real_root / "hr" / "pay.md"):
        with pytest.raises(RetryLater):
            connector.fetch(str(path))
    with pytest.raises(ItemPrivate):
        connector.fetch(str(root / "hr" / "pay.md"))
    assert opened == []


def test_unreadable_subfolder_is_reported(tree):
    tree.chmod("locked", 0)
    listing = tree.connector().list_items()
    assert listing.unreadable == [tree.path("locked")]
    assert tree.path("a.md") in ids(listing)


def test_files_whose_metadata_cannot_be_read_are_unreadable(tree):
    tree.chmod("locked", 0o400)  # names can be listed, but nothing inside can be examined
    listing = tree.connector(private=["**/pay.md"]).list_items()
    assert listing.unreadable == [tree.path("locked/c.md")]


def test_error_partway_through_a_folder_makes_it_all_unreadable(tree, monkeypatch):
    fail_open(monkeypatch, tree.path("sub"), errno.EIO)
    listing = tree.connector().list_items()
    assert listing.unreadable == [tree.path("sub")]
    assert tree.path("sub/b.md") not in ids(listing)


def test_read_error_in_a_folder_is_not_an_empty_folder(tree, monkeypatch):
    real = os.listdir
    inode = os.stat(tree.path("sub")).st_ino

    def failing(folder):
        names = real(folder)
        if os.stat(folder).st_ino == inode:
            raise OSError(errno.EIO, "I/O error")
        return names

    monkeypatch.setattr(os, "listdir", failing)
    listing = tree.connector().list_items()
    assert listing.unreadable == [tree.path("sub")]
    assert tree.path("sub/b.md") not in ids(listing)


def test_entries_that_vanish_during_the_scan_are_left_out(tree, monkeypatch):
    real = os.listdir

    def vanishing(folder):
        names = real(folder)
        if "sub" in names:
            shutil.rmtree(tree.path("sub"))
            tree.path_obj("a.md").unlink()
        return names

    monkeypatch.setattr(os, "listdir", vanishing)
    listing = tree.connector().list_items()
    assert ids(listing) == [tree.path("hr/pay.md"), tree.path("locked/c.md")]
    assert listing.unreadable == []


def test_folder_swapped_for_a_symlink_while_opening_is_not_listed(tree, monkeypatch):
    outside = tree.root.with_name("outside")
    outside.mkdir()
    (outside / "x.md").write_bytes(b"x")

    def swap():
        shutil.rmtree(tree.path("sub"))
        tree.path_obj("sub").symlink_to(outside)

    after_open(monkeypatch, tree.path("sub"), swap)
    assert not any("/sub" in i for i in ids(tree.connector().list_items()))


def test_names_that_are_not_utf8_are_left_out(tree, monkeypatch):
    real = os.listdir
    monkeypatch.setattr(os, "listdir", lambda folder: [*real(folder), "bad\udcff.md"])
    listing = tree.connector().list_items()
    assert len(listing.items) == 4
    assert (listing.unreadable, listing.private_count) == ([], 0)


# Fetching


def test_fetch_reads_at_most_one_byte_over_the_limit(tree):
    path = tree.write("big.txt", b"x" * (MAX_BYTES + 100))
    assert len(tree.connector().fetch(path)) == MAX_BYTES + 1


def test_missing_folder_outside_and_non_file_are_gone(tree):
    outside = tree.root.with_name("docs-other")
    outside.mkdir()
    (outside / "x.md").write_bytes(b"x")
    for path in (
        tree.path("nope.md"),
        tree.path("nope/x.md"),
        tree.path("a.md/x.md"),
        tree.path("sub"),
        str(tree.root),
        str(tree.root) + "/",
        str(outside / "x.md"),
    ):
        with pytest.raises(ItemGone):
            tree.connector().fetch(path)


def test_only_the_letter_case_of_a_path_may_differ(tree):
    if os.path.exists(tree.path("A.MD")):  # harmless: rules and access ignore case
        assert tree.connector().fetch(tree.path("A.MD")) == b"text"
    for alias in (f"{tree.root}//a.md", tree.path("a.md") + "/"):
        with pytest.raises(ItemGone):
            tree.connector().fetch(alias)


def test_other_letter_case_of_a_private_path_is_private_and_never_opened(tree, monkeypatch):
    opened = spy_on_os_open(monkeypatch)
    for rule in ("**/hr", tree.path("hr/pay.md")):
        for alias in ("HR/pay.md", "hr/PAY.MD"):
            with pytest.raises(ItemPrivate):
                tree.connector(private=[rule]).fetch(tree.path(alias))
    assert opened == []


def test_nothing_is_opened_through_a_symlinked_folder(tree, monkeypatch):
    tree.path_obj("alias").symlink_to(tree.path("hr"))
    opened = spy_on_os_open(monkeypatch)
    with pytest.raises(ItemGone):
        tree.connector(private=["**/hr"]).fetch(tree.path("alias/pay.md"))
    assert not any("pay.md" in p for p in opened)


def test_ambiguous_paths_are_private_and_never_opened(tree, monkeypatch):
    opened = spy_on_os_open(monkeypatch)
    for path in (
        "a.md",
        f"{tree.root}/sub/../a.md",
        f"{tree.root}/a\x00.md",
        f"{tree.root}/./a.md",
    ):
        with pytest.raises(ItemPrivate):
            tree.connector().fetch(path)
    assert opened == []


@pytest.mark.parametrize("locked", ["locked", "locked/c.md"])
def test_permission_denied_is_unreadable(tree, locked):
    tree.chmod(locked, 0)
    with pytest.raises(ItemUnreadable):
        tree.connector().fetch(tree.path("locked/c.md"))


def test_missing_root_is_not_a_missing_item(tree):
    shutil.rmtree(tree.root)
    with pytest.raises(RetryLater):
        tree.connector().fetch(tree.path("a.md"))


@pytest.mark.parametrize("replaced", [False, True])
def test_root_that_goes_away_during_fetch_is_not_a_missing_item(tree, monkeypatch, replaced):
    def unmount():
        tree.root.rename(tree.root.with_name("away"))
        if replaced:
            tree.root.mkdir()

    after_open(monkeypatch, tree.path("a.md"), unmount)
    with pytest.raises(RetryLater):
        tree.connector().fetch(tree.path("a.md"))


def test_other_io_error_is_retried(tree, monkeypatch):
    fail_open(monkeypatch, tree.path("a.md"), errno.EIO)
    with pytest.raises(RetryLater):
        tree.connector().fetch(tree.path("a.md"))


def test_parent_swapped_for_a_symlink_exposes_nothing(tree, monkeypatch):
    tree.write("hr/b.md", b"secret")

    def swap():
        tree.path_obj("sub").rename(tree.path("old"))
        tree.path_obj("sub").symlink_to(tree.path("hr"))

    after_open(monkeypatch, tree.path("sub/b.md"), swap)
    with pytest.raises(ItemGone):
        tree.connector(private=["**/hr"]).fetch(tree.path("sub/b.md"))


def test_file_replaced_while_opening_is_retried_not_gone(tree, monkeypatch):
    tree.write("new.md", b"new")
    after_open(
        monkeypatch, tree.path("a.md"), lambda: os.replace(tree.path("new.md"), tree.path("a.md"))
    )
    with pytest.raises(RetryLater):
        tree.connector().fetch(tree.path("a.md"))


def test_descriptors_are_always_closed(tree, monkeypatch):
    before = open_descriptors()
    connector = tree.connector()
    connector.list_items()
    connector.fetch(tree.path("a.md"))
    after_open(monkeypatch, tree.path("sub/b.md"), lambda: tree.path_obj("sub/b.md").unlink())
    with pytest.raises(ItemGone):
        connector.fetch(tree.path("sub/b.md"))
    assert open_descriptors() == before


def test_error_messages_contain_no_names(tree, monkeypatch):
    tree.chmod("locked", 0)
    connector = tree.connector(private=["**/hr"])
    errors = []
    for name in ("hr/pay.md", "nope.md", "locked/c.md"):
        with pytest.raises((ItemPrivate, ItemGone, ItemUnreadable)) as caught:
            connector.fetch(tree.path(name))
        errors.append(caught.value)
    fail_open(monkeypatch, tree.path("a.md"), errno.EIO)
    with pytest.raises(RetryLater) as caught:
        connector.fetch(tree.path("a.md"))
    errors.append(caught.value)
    tree.restore()
    shutil.rmtree(tree.root)
    with pytest.raises(RetryLater) as caught:
        connector.list_items()
    errors.append(caught.value)
    for e in errors:
        assert "/" not in str(e)
        assert ".md" not in str(e)
        assert e.__cause__ is None
        assert e.__context__ is None or e.__suppress_context__
