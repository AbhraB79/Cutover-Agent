"""TEST-ONLY plan fetchers (v0.24). Never registered in adapters.plan_fetch.FETCHERS (checked in
tests/test_plan_source_contract.py): production can only build the sources listed there."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from datetime import UTC, datetime

from cutover.adapters.plan_fetch import FetchedPlan, PlanFetcher, PlanStat


class FakeRemoteSource(PlanFetcher):
    """A 'remote' plan served from memory with an etag, like SharePoint will be in 1c.

    content: the bytes, or a function returning them (so a test can change the remote file).
    The etag is the content's sha256 unless given; fetch_calls counts downloads.
    """

    source_type = "fake_remote"
    version_reliable = True

    def __init__(self, content: bytes | Callable[[], bytes | None], label: str = "cutover_plan.xlsx",
                 etag: str | None = None) -> None:
        self._content = content
        self._label = label
        self._etag = etag
        self.fetch_calls = 0

    @property
    def label(self) -> str:
        return self._label

    def _bytes(self) -> bytes | None:
        return self._content() if callable(self._content) else self._content

    def stat(self) -> PlanStat | None:
        data = self._bytes()
        if data is None:
            return None
        etag = self._etag or hashlib.sha256(data).hexdigest()[:16]
        # an old modified time: the watcher's "still being written" rule never delays a remote file
        return PlanStat(label=self._label, version=etag, size=len(data),
                        modified_utc=datetime(2026, 1, 1, tzinfo=UTC).replace(tzinfo=None))

    def fetch(self) -> FetchedPlan:
        self.fetch_calls += 1
        st = self.stat()
        if st is None:
            raise FileNotFoundError(self._label)
        return FetchedPlan(stat=st, content=self._bytes())
