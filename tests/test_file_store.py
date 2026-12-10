"""v0.23 FileStore: strict keys, stays under its root, atomic, size-capped."""

import pytest

from cutover.adapters.file_store import MAX_FILE_BYTES, FileStoreError, LocalFileStore, make_file_store
from cutover.config import Settings


def test_put_get_delete_roundtrip(tmp_path):
    store = LocalFileStore(tmp_path / "files")
    assert store.get("branding/logo.png") is None
    store.put("branding/logo.png", b"abc")
    assert store.get("branding/logo.png") == b"abc"
    store.put("branding/logo.png", b"def")
    assert store.get("branding/logo.png") == b"def"
    assert [p.name for p in (tmp_path / "files" / "branding").iterdir()] == ["logo.png"]  # no temp left
    store.delete("branding/logo.png")
    store.delete("branding/logo.png")  # absent is fine
    assert store.get("branding/logo.png") is None


@pytest.mark.parametrize("key", ["../x", "/etc/passwd", "a/../../b", "A/b", "a//b", "", "a/.hidden", "a\\b",
                                 "a/b/c/d/e/f"])
def test_bad_keys_are_refused(tmp_path, key):
    store = LocalFileStore(tmp_path)
    with pytest.raises(FileStoreError):
        store.put(key, b"x")
    with pytest.raises(FileStoreError):
        store.get(key)


def test_oversize_is_refused(tmp_path):
    with pytest.raises(FileStoreError):
        LocalFileStore(tmp_path).put("a/b.png", b"x" * (MAX_FILE_BYTES + 1))


def test_root_comes_from_settings_not_a_hard_coded_path(tmp_path):
    store = make_file_store(Settings(file_store_dir=str(tmp_path / "fs")))
    store.put("branding/x.png", b"1")
    assert (tmp_path / "fs" / "branding" / "x.png").read_bytes() == b"1"
    assert Settings().file_store_dir == "/data/files"
