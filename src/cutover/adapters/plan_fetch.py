"""PlanFetcher (v0.24, Client Configurability 1b): WHERE the plan file comes from, read-only.

WHY a layer in front of the importer: today the plan is a local Excel file; a later phase (1c) reads it
from SharePoint through Microsoft Graph. The importer (ExcelPlanSource -> build_plan -> persist) must not
change for that. A fetcher only answers three questions: is the file there and which version is it
(stat), and give me its content (fetch). FetchedPlan.local_path() hands the importer a local file:
the real file for a local source (no copy, so the import is exactly as before), a private temporary copy
named after the source label for a remote one.

READ-ONLY on purpose: a fetcher has no write method. The agent's existing write-back to the plan
(engine/plan_sync, the Test lab) still goes through ExcelPlanSource on the file in force; see
docs/AZURE_READINESS.md for the open 1c decision on write-back to a remote plan.

FETCHERS is THE production registry. Only "local" exists in 1b; test fakes are never registered here
(tests/test_plan_source_contract.py checks this).
"""

from __future__ import annotations

import hashlib
import tempfile
from abc import ABC, abstractmethod
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar

SOURCE_LOCAL = "local"


class PlanLocationError(ValueError):
    """The configured location is not acceptable (for example outside the plan folder). Safe to show."""


@dataclass(frozen=True)
class PlanStat:
    """What a source can say without reading the content."""

    label: str  # file name shown in the UI, the import report and the audit events
    version: str  # local: modified time + size; remote (1c): the etag
    size: int
    modified_utc: datetime | None = None


@dataclass(frozen=True)
class FetchedPlan:
    """One read of the plan: either a local file (path) or downloaded bytes (content)."""

    stat: PlanStat
    path: Path | None = None
    content: bytes | None = None

    @property
    def label(self) -> str:
        return self.stat.label

    def sha256(self) -> str:
        h = hashlib.sha256()
        if self.path is not None:
            with self.path.open("rb") as f:
                for chunk in iter(lambda: f.read(1 << 16), b""):
                    h.update(chunk)
        else:
            h.update(self.content or b"")
        return h.hexdigest()

    @contextmanager
    def local_path(self) -> Iterator[Path]:
        """A local file the importer can open. Remote content goes to a private temp folder under the
        label's name (so the import report and events name the same file) and is removed afterwards."""
        if self.path is not None:
            yield self.path
            return
        with tempfile.TemporaryDirectory(prefix="cutover-plan-") as d:
            p = Path(d) / Path(self.stat.label).name
            p.write_bytes(self.content or b"")
            yield p


class PlanFetcher(ABC):
    """Where the cutover plan lives (read-only)."""

    source_type: ClassVar[str]
    # True when stat().version changes whenever the content changes (an etag): the plan watcher may then
    # skip an unchanged file without downloading it. False (local): the watcher hashes the file every
    # tick, exactly as before v0.24 (a copy that keeps the modified time must still be noticed).
    version_reliable: ClassVar[bool]

    @property
    @abstractmethod
    def label(self) -> str:
        """Short name for the UI and the audit (a file name, never a full remote URL with tokens)."""

    @abstractmethod
    def stat(self) -> PlanStat | None:
        """Metadata of the current plan, or None when there is no plan file. PlanLocationError when the
        location itself is refused."""

    @abstractmethod
    def fetch(self) -> FetchedPlan:
        """The current plan. Raises FileNotFoundError when it is missing, OSError when unreadable."""


class LocalFileSource(PlanFetcher):
    """Today's behaviour: the plan is a file on the agent's own disk (PLAN_PATH or an Admin-chosen file).

    folder: when given (an Admin-chosen file), the file must really be inside it, so a symbolic link
    cannot point the agent at a file elsewhere. PLAN_PATH from .env is trusted as configured (folder=None).
    """

    source_type = SOURCE_LOCAL
    version_reliable = False

    def __init__(self, path: str | Path, folder: str | Path | None = None) -> None:
        self.path = Path(path)
        self.folder = Path(folder) if folder is not None else None

    @property
    def label(self) -> str:
        return self.path.name

    def _check_inside(self) -> None:
        if self.folder is None:
            return
        try:
            inside = self.path.resolve().parent == self.folder.resolve()
        except OSError:
            inside = False
        if not inside:
            raise PlanLocationError("the selected plan file is not inside the plan folder")

    def stat(self) -> PlanStat | None:
        self._check_inside()
        try:
            st = self.path.stat()
        except FileNotFoundError:
            return None
        if not self.path.is_file():
            return None
        modified = datetime.fromtimestamp(st.st_mtime, UTC).replace(tzinfo=None)
        return PlanStat(label=self.label, version=f"{st.st_mtime_ns}-{st.st_size}", size=st.st_size,
                        modified_utc=modified)

    def fetch(self) -> FetchedPlan:
        st = self.stat()
        if st is None:
            raise FileNotFoundError(f"plan file not found: {self.label}")
        return FetchedPlan(stat=st, path=self.path)


# THE production registry: source_type -> fetcher class. 1c adds "sharepoint".
FETCHERS: dict[str, type[PlanFetcher]] = {SOURCE_LOCAL: LocalFileSource}
