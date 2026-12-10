"""FileStore: where uploaded client files live (v0.23: the client logo).

WHY an interface: on Azure (one deployment per client) the files go to Azure Blob Storage or Azure
Files; only make_file_store() changes. The DB stores the KEY, never a path, so a key works with any
implementation.

Keys are strict: lowercase segments of [a-z0-9._-] joined by '/', no '..', no absolute paths. The
local implementation also checks that the resolved path stays under its root (defence in depth).
The store holds bytes only; callers validate and re-encode content BEFORE put() (engine/branding.py).
"""

from __future__ import annotations

import os
import re
import tempfile
from abc import ABC, abstractmethod
from pathlib import Path

from cutover.config import Settings

KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*(/[a-z0-9][a-z0-9._-]*){0,3}$")
MAX_FILE_BYTES = 5 * 1024 * 1024


class FileStoreError(ValueError):
    """Bad key or oversize content."""


def check_key(key: str) -> str:
    if not isinstance(key, str) or not KEY_RE.match(key) or ".." in key or len(key) > 200:
        raise FileStoreError("invalid file key")
    return key


class FileStore(ABC):
    @abstractmethod
    def put(self, key: str, data: bytes) -> None: ...

    @abstractmethod
    def get(self, key: str) -> bytes | None:
        """The bytes, or None when absent."""

    @abstractmethod
    def delete(self, key: str) -> None:
        """Remove the file; absent is fine."""


class LocalFileStore(FileStore):
    """Files under a root folder (FILE_STORE_DIR, default /data/files). Atomic writes (temp + rename)."""

    def __init__(self, root: str | Path) -> None:
        self._root = Path(root)

    def _path(self, key: str) -> Path:
        check_key(key)
        root = self._root.resolve()
        path = (root / key).resolve()
        if root not in path.parents:
            raise FileStoreError("invalid file key")
        return path

    def put(self, key: str, data: bytes) -> None:
        if not isinstance(data, bytes) or len(data) > MAX_FILE_BYTES:
            raise FileStoreError("file too large")
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def get(self, key: str) -> bytes | None:
        path = self._path(key)
        try:
            return path.read_bytes()
        except FileNotFoundError:
            return None

    def delete(self, key: str) -> None:
        self._path(key).unlink(missing_ok=True)


def make_file_store(settings: Settings) -> FileStore:
    """The configured store. Azure later: a Blob / Files implementation selected here."""
    return LocalFileStore(settings.file_store_dir)
