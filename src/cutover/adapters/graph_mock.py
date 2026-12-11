"""TEST-ONLY mock of Microsoft Graph for the dev copy (v0.26): MS_GRAPH_MODE=mock.

WHY: no Microsoft tenant exists yet, but the Cutover Manager must be able to exercise the SharePoint source,
the eTag polling, write-back, conflicts and external changes by hand. FolderGraphClient serves the .xlsx named
by the SharePoint URL's file name from MS_MOCK_DIR (/data/mock-sharepoint). Editing that file by hand is an
"external change"; its writes are "own writes".

It can NEVER run in production: mock_refusal() refuses it unless MAIL_PROVIDER=mock, CHAT_PROVIDER=mock and
DRY_RUN=true (the same test-mode gate as the Test lab reset), and every screen that shows the source says MOCK.
MS_GRAPH_MODE and MS_MOCK_DIR are PROTECTED settings (never Admin-editable). No network is used at all.

Emulated: eTag/cTag from the content hash (the eTag also changes on every write), lastModifiedBy ("Mock user"
for a hand edit, the mock app for its own writes), If-Match -> 412, "<file>.locked" next to the file -> 423.
update_cells edits the cells with openpyxl (the real workbook API edits them in place).
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import urllib.parse
from datetime import UTC, datetime
from pathlib import Path

import openpyxl

from cutover.adapters.graph_client import CellWrite, GraphClient, ItemMeta, ItemRef, _error
from cutover.config import Settings

MOCK_APP_ID = "00000000-0000-0000-0000-00000000a99e"
MOCK_APP_NAME = "Cutover agent (MOCK app)"
MOCK_USER_NAME = "Mock user"


def mock_refusal(settings: Settings) -> str | None:
    """None = the mock may run. Mirrors the Test lab test-mode gate; never overridable."""
    if settings.mail_provider != "mock" or settings.chat_provider != "mock" or not settings.dry_run:
        return "mock Graph is test-mode only (needs MAIL_PROVIDER=mock, CHAT_PROVIDER=mock, DRY_RUN=true)"
    return None


class FolderGraphClient(GraphClient):
    is_mock = True
    app_id = MOCK_APP_ID

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    # -- helpers
    def _path(self, ref: ItemRef) -> Path:
        name = Path(ref.item_id).name
        if not name.lower().endswith(".xlsx") or name != ref.item_id:
            raise _error("not_found", 404)
        return self.root / name

    def _side(self, path: Path) -> Path:
        return path.with_name(f".{path.name}.mockmeta.json")

    def _read_side(self, path: Path) -> dict:
        try:
            data = json.loads(self._side(path).read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _meta(self, path: Path) -> ItemMeta:
        try:
            data, st = path.read_bytes(), path.stat()
        except FileNotFoundError:
            raise _error("not_found", 404) from None
        sha = hashlib.sha256(data).hexdigest()[:20]
        side = self._read_side(path)
        writes = int(side.get("writes", 0)) if isinstance(side.get("writes"), int) else 0
        own = side.get("sha") == sha
        return ItemMeta(name=path.name, etag=f'"{{{sha}}},{writes}"', ctag=f'"c:{{{sha}}}"', size=len(data),
                        last_modified=datetime.fromtimestamp(st.st_mtime, UTC).replace(tzinfo=None),
                        modified_by=MOCK_APP_NAME if own else MOCK_USER_NAME,
                        modified_by_app_id=MOCK_APP_ID if own else None)

    def _check_write(self, path: Path, if_match: str) -> None:
        if path.with_name(path.name + ".locked").exists():
            raise _error("locked", 423)
        if self._meta(path).etag != if_match:
            raise _error("conflict", 412)

    def _save(self, path: Path, data: bytes) -> ItemMeta:
        fd, tmp = tempfile.mkstemp(prefix=".~mock-", suffix=".xlsx", dir=path.parent)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
        side = self._read_side(path)
        writes = (int(side.get("writes", 0)) if isinstance(side.get("writes"), int) else 0) + 1
        self._side(path).write_text(json.dumps({"sha": hashlib.sha256(data).hexdigest()[:20], "writes": writes}),
                                    encoding="utf-8")
        return self._meta(path)

    # -- GraphClient
    def resolve(self, file_url: str) -> ItemRef:
        name = urllib.parse.unquote(urllib.parse.urlsplit(file_url).path.rsplit("/", 1)[-1])
        if not name or Path(name).name != name or not (self.root / name).is_file():
            raise _error("not_found", 404)
        return ItemRef("mock-drive", name)

    def metadata(self, ref: ItemRef) -> ItemMeta:
        return self._meta(self._path(ref))

    def download(self, ref: ItemRef, max_bytes: int) -> bytes:
        path = self._path(ref)
        if path.stat().st_size > max_bytes:
            raise _error("too_large")
        return path.read_bytes()

    def upload(self, ref: ItemRef, data: bytes, if_match: str) -> ItemMeta:
        path = self._path(ref)
        self._check_write(path, if_match)
        return self._save(path, data)

    def update_cells(self, ref: ItemRef, cells: list[CellWrite], if_match: str) -> ItemMeta:
        path = self._path(ref)
        self._check_write(path, if_match)
        wb = openpyxl.load_workbook(path)
        try:
            for c in cells:
                ws = wb[c.sheet]
                cell = ws[c.address]
                value = c.value
                if isinstance(value, str) and value.startswith("'"):
                    value = value[1:]  # Excel: a leading apostrophe = literal text (not stored)
                cell.value = value
                if isinstance(value, str):
                    cell.data_type = "s"  # literal text, never a formula
            with tempfile.TemporaryDirectory() as d:
                out = Path(d) / "x.xlsx"
                wb.save(out)
                data = out.read_bytes()
        finally:
            wb.close()
        return self._save(path, data)

    def test(self, file_url: str | None) -> str:
        if not self.root.is_dir():
            return f"MOCK: folder {self.root.name} not found"
        return "MOCK sign-in ok" + (", file found" if file_url and self._exists(file_url) else "")

    def _exists(self, file_url: str) -> bool:
        try:
            self.resolve(file_url)
            return True
        except Exception:  # noqa: BLE001
            return False
