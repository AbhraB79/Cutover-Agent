"""Group page items by task ID (Simulated Inbox emails, Simulated Teams chats). Pure, tested.

One shared helper so both pages group, sort and search the same way:
- natural_key(): "TS-LEG-002" < "TS-LEG-010" (number runs compare as numbers), letters compare
  case-insensitively, so "ts-leg-003" sits between them;
- group_by_task(): items with no task are NOT grouped (the caller shows them separately, e.g. the
  Inbox "General" group); groups are ordered "natural" (by task ID) or "newest" (latest item
  first); items inside a group are oldest first; query filters by task ID or name.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Generic, TypeVar

T = TypeVar("T")
_RUN = re.compile(r"(\d+)")


def natural_key(task_id: str) -> tuple:
    """Sort key: digit runs as integers, everything else case-insensitive ('TS-LEG-002' < 'TS-LEG-010')."""
    parts = _RUN.split(task_id or "")
    return tuple((0, int(p), "") if p.isdigit() else (1, 0, p.casefold()) for p in parts if p != "")


def matches(query: str, task_id: str, name: str) -> bool:
    q = (query or "").strip().casefold()
    return not q or q in (task_id or "").casefold() or q in (name or "").casefold()


@dataclass
class TaskGroup(Generic[T]):
    task_id: str
    name: str
    items: list[T] = field(default_factory=list)  # oldest first
    times: list[datetime] = field(default_factory=list)  # parallel to items

    @property
    def latest(self) -> T | None:
        return self.items[-1] if self.items else None

    @property
    def latest_time(self) -> datetime | None:
        return self.times[-1] if self.times else None


def group_by_task(items: Iterable[T], *, task_of: Callable[[T], str | None], time_of: Callable[[T], datetime],
                  names: dict[str, Any], query: str = "", order: str = "natural") -> list[TaskGroup[T]]:
    """Items with a task, grouped per task ID; groups filtered by query and ordered by `order`."""
    if order not in ("natural", "newest"):
        raise ValueError("order must be 'natural' or 'newest'")
    by: dict[str, TaskGroup[T]] = {}
    for it in sorted(items, key=time_of):  # oldest first inside every group
        tid = task_of(it)
        if not tid:
            continue
        g = by.setdefault(tid, TaskGroup(tid, str(names.get(tid) or "")))
        g.items.append(it)
        g.times.append(time_of(it))
    groups = [g for g in by.values() if matches(query, g.task_id, g.name)]
    if order == "natural":
        return sorted(groups, key=lambda g: natural_key(g.task_id))
    return sorted(groups, key=lambda g: (g.latest_time is not None, g.latest_time), reverse=True)


def without_task(items: Iterable[T], *, task_of: Callable[[T], str | None],
                 time_of: Callable[[T], datetime]) -> list[T]:
    """The items that belong to no task, oldest first (the Inbox "General" group)."""
    return sorted((it for it in items if not task_of(it)), key=time_of)
