"""Phase 18 Part 2: "Progress by stream" for the Dashboard (Cutover Manager and Leadership only).

READ-ONLY and pure (except record_export, which writes ONE audit event). Every task's bucket comes
from the shared Phase 14 classifier (TaskRow.group, engine.categories); nothing here re-implements a
readiness rule:
    Complete                   = Completed
    Not started / In progress  = Waiting + Ready - Notified (includes status In Progress)
                                 + Unassigned ready + Held by pause
    On Hold                    = Blocked (Blocked, On Hold - Manager and quarantined tasks)
Auto summary tasks are left out everywhere (queries.work_rows). "Reviewed" and "Category" are the
plan's information-only columns (Part 1).

Phase 19: category_tree() groups the same filtered tasks by the plan's Category, then calls build() per
category, so the Category -> Stream -> Task tree uses exactly the Progress by stream mapping. BLANK_PHASE
selects the tasks without a Cutover Phase ("(none)").

Due next N: not Completed, and the planned end (from the plan, or derived by the forecast engine:
TaskRow.planned_end) lies in [now, now + window]. Tasks without a planned end are never guessed: they
are counted in no_planned_end for the footnote.
"""

from __future__ import annotations

import csv
import io
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta

from sqlalchemy import Engine
from sqlalchemy.orm import Session

from cutover.clock import Clock
from cutover.db import record_event, to_naive_utc
from cutover.engine.access import AccessError, Principal, Role
from cutover.engine.categories import Category
from cutover.engine.queries import TaskRow, work_rows

ROLES = (Role.CUTOVER_MANAGER, Role.LEADERSHIP)  # who may see the section and export it
NO_STREAM = "(No stream)"
NO_CATEGORY = "(No category)"  # Phase 19: blank plan Category
BLANK_PHASE = ""  # Phase 19: Filters(phase=BLANK_PHASE) = only tasks without a Cutover Phase
NO_PHASE = "(none)"  # how the blank phase is shown (pill, audit filters)
TOTAL = "Total"
ALL = "All"
TASK_EXECUTION, REVIEW_STATUS = "Task execution status", "Review status"
DISTRIBUTIONS = (TASK_EXECUTION, REVIEW_STATUS)

COMPLETE_LABEL = "Complete"
NOT_STARTED_LABEL = "Not started / In progress"
ON_HOLD_LABEL = "On Hold"
REVIEWED_LABEL = "Reviewed"
NOT_REVIEWED_LABEL = "Not reviewed"
HELP = {
    COMPLETE_LABEL: "Tasks in the Completed category.",
    NOT_STARTED_LABEL: "Tasks not completed and not on hold: Waiting, Ready - Notified (this includes tasks whose "
                       "status is In Progress), Unassigned ready and Held by pause.",
    ON_HOLD_LABEL: "Tasks in the Blocked category: Blocked, On Hold - Manager, or quarantined because of a plan "
                   "error.",
    REVIEWED_LABEL: "Tasks marked Yes in the plan's Reviewed column (information only), and their share of the "
                    "stream's tasks.",
    "Total": "All tasks of the stream that match the filters (Auto summary tasks excluded).",
    "Pending": "Total minus Complete.",
}
EXPORT_EVENT = "dashboard_export"
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")  # spreadsheet formula injection (OWASP CSV injection)

_NOT_STARTED = frozenset({Category.WAITING, Category.READY_NOTIFIED, Category.UNASSIGNED, Category.HELD})


def due_label(window_min: int) -> str:
    """'Due next 2 h' (whole hours) or 'Due next 90 min'."""
    return f"Due next {window_min // 60} h" if window_min % 60 == 0 else f"Due next {window_min} min"


@dataclass(frozen=True)
class StreamRow:
    stream: str
    complete: int = 0
    not_started: int = 0
    on_hold: int = 0
    reviewed: int = 0
    due_soon: int = 0

    @property
    def total(self) -> int:
        return self.complete + self.not_started + self.on_hold

    @property
    def pending(self) -> int:
        return self.total - self.complete

    @property
    def not_reviewed(self) -> int:
        return self.total - self.reviewed

    @property
    def reviewed_pct(self) -> float:
        return 100.0 * self.reviewed / self.total if self.total else 0.0


@dataclass(frozen=True)
class Filters:
    phase: str | None = None      # None = All; BLANK_PHASE = only tasks without a phase
    category: str | None = None   # None = All (the plan's Category column)
    pending_only: bool = False

    def as_dict(self) -> dict:
        phase = ALL if self.phase is None else (NO_PHASE if self.phase == BLANK_PHASE else self.phase)
        return {"phase": phase, "category": self.category or ALL, "pending_only": self.pending_only}


@dataclass(frozen=True)
class StreamTable:
    rows: tuple[StreamRow, ...]
    total: StreamRow
    no_planned_end: int           # open tasks (after filters) without a planned end: not in "Due next"
    window_min: int
    filters: Filters = field(default_factory=Filters)


def _text(value: str | None) -> str | None:
    value = (value or "").strip()
    return value or None


def options(rows: Iterable[TaskRow]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Distinct Cutover Phase and Category values in the viewer's rows (blank left out), sorted.
    An empty tuple means: hide that filter."""
    work = work_rows(list(rows))
    phases = sorted({p for r in work if (p := _text(r.phase))}, key=str.casefold)
    cats = sorted({c for r in work if (c := _text(r.plan_category))}, key=str.casefold)
    return tuple(phases), tuple(cats)


def has_blank_phase(rows: Iterable[TaskRow]) -> bool:
    """True when at least one counted task has no Cutover Phase (the page then offers "(none)")."""
    return any(_text(r.phase) is None for r in work_rows(list(rows)))


def matches(r: TaskRow, filters: Filters) -> bool:
    """THE filter of both Dashboard sections (Phase 18 table, Phase 19 tree)."""
    return ((filters.phase is None or (_text(r.phase) or BLANK_PHASE) == filters.phase)
            and (filters.category is None or _text(r.plan_category) == filters.category)
            and (not filters.pending_only or r.group != Category.COMPLETED))


def _bucket(row: StreamRow, r: TaskRow) -> StreamRow:
    if r.group == Category.COMPLETED:
        return replace(row, complete=row.complete + 1, reviewed=row.reviewed + r.reviewed)
    if r.group == Category.BLOCKED:
        return replace(row, on_hold=row.on_hold + 1, reviewed=row.reviewed + r.reviewed)
    if r.group in _NOT_STARTED:
        return replace(row, not_started=row.not_started + 1, reviewed=row.reviewed + r.reviewed)
    raise ValueError(f"unknown readiness category {r.group!r}")  # never guess a bucket


def build(rows: Iterable[TaskRow], now: datetime, window_min: int, filters: Filters = Filters()) -> StreamTable:
    """One row per Stream (sorted by name, "(No stream)" last) and a total row, for the filtered tasks."""
    work = [r for r in work_rows(list(rows)) if matches(r, filters)]
    end = now + timedelta(minutes=window_min)
    by_stream: dict[str, StreamRow] = {}
    no_end = 0
    for r in work:
        name = _text(r.stream) or NO_STREAM
        row = _bucket(by_stream.get(name, StreamRow(name)), r)
        if r.group != Category.COMPLETED:
            if r.planned_end is None:
                no_end += 1
            elif now <= r.planned_end <= end:
                row = replace(row, due_soon=row.due_soon + 1)
        by_stream[name] = row
    ordered = sorted(by_stream.values(), key=lambda x: (x.stream == NO_STREAM, x.stream.casefold(), x.stream))
    total = StreamRow(TOTAL, complete=sum(x.complete for x in ordered), not_started=sum(x.not_started for x in ordered),
                      on_hold=sum(x.on_hold for x in ordered), reviewed=sum(x.reviewed for x in ordered),
                      due_soon=sum(x.due_soon for x in ordered))
    return StreamTable(tuple(ordered), total, no_end, window_min, filters)


# --- Phase 19: Category -> Stream -> Task tree ------------------------------------------------------------


@dataclass(frozen=True)
class StreamNode:
    row: StreamRow                 # the stream's counts (build() of its category)
    tasks: tuple[TaskRow, ...]     # the stream's tasks (plan order; the page sorts by natural task ID)


@dataclass(frozen=True)
class CategoryNode:
    category: str                  # the plan's Category, or NO_CATEGORY
    row: StreamRow                 # the category's counts (= the total row of build() over its tasks)
    streams: tuple[StreamNode, ...]


@dataclass(frozen=True)
class CategoryTree:
    categories: tuple[CategoryNode, ...]
    total: StreamRow               # grand total over every category
    no_planned_end: int
    window_min: int
    filters: Filters = field(default_factory=Filters)


def _sorted_names(names: Iterable[str], last: str) -> list[str]:
    return sorted(set(names), key=lambda n: (n == last, n.casefold(), n))


def category_tree(rows: Iterable[TaskRow], now: datetime, window_min: int, phase: str | None = None) -> CategoryTree:
    """Level 1 = Category, level 2 = Stream, level 3 = tasks; counts from build() per category (the same
    mapping as Progress by stream). Auto summary tasks excluded; the phase filter as in Filters."""
    filters = Filters(phase=phase)
    work = [r for r in work_rows(list(rows)) if matches(r, filters)]
    by_cat: dict[str, list[TaskRow]] = {}
    for r in work:
        by_cat.setdefault(_text(r.plan_category) or NO_CATEGORY, []).append(r)
    nodes = []
    for name in _sorted_names(by_cat, NO_CATEGORY):
        tasks = by_cat[name]
        table = build(tasks, now, window_min)
        by_stream: dict[str, list[TaskRow]] = {}
        for r in tasks:
            by_stream.setdefault(_text(r.stream) or NO_STREAM, []).append(r)
        streams = tuple(StreamNode(row, tuple(by_stream[row.stream])) for row in table.rows)
        nodes.append(CategoryNode(name, replace(table.total, stream=name), streams))
    grand = build(work, now, window_min)
    return CategoryTree(tuple(nodes), replace(grand.total, stream=TOTAL), grand.no_planned_end, window_min, filters)


# --- export (role-checked, audited) ----------------------------------------------------------------------


def _check(principal: Principal) -> None:
    if principal.role not in ROLES:
        raise AccessError("Progress by stream is for the Cutover Manager and Leadership only")


def safe_cell(value: object) -> object:
    """Spreadsheet formula injection: a text cell starting with = + - @ (or tab / CR) gets a leading
    apostrophe, so Excel shows it as text instead of running it. Numbers are left as numbers."""
    if isinstance(value, str) and value.startswith(_FORMULA_START):
        return "'" + value
    return value


def csv_rows(table: StreamTable) -> list[list[object]]:
    header = ["Stream", REVIEWED_LABEL, "Reviewed %", COMPLETE_LABEL, NOT_STARTED_LABEL, ON_HOLD_LABEL, "Total",
              "Pending", due_label(table.window_min)]
    body = [[r.stream, r.reviewed, round(r.reviewed_pct), r.complete, r.not_started, r.on_hold, r.total, r.pending,
             r.due_soon] for r in (*table.rows, table.total)]
    return [header, *body]


def export_csv(principal: Principal, table: StreamTable) -> bytes:
    """The table as currently filtered, as CSV (UTF-8 with BOM, so Excel reads it). Role-checked in code."""
    _check(principal)
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    for line in csv_rows(table):
        writer.writerow([safe_cell(c) for c in line])
    return buf.getvalue().encode("utf-8-sig")


def record_export(engine: Engine, principal: Principal, table: StreamTable, clock: Clock, *, actor: str) -> None:
    """ONE append-only audit event per export: who, which filters, how many rows. Never cell contents."""
    _check(principal)
    with Session(engine) as s, s.begin():
        record_event(s, actor=actor, event_type=EXPORT_EVENT, sim_utc=to_naive_utc(clock.now()),
                     entity_type="dashboard", entity_id="progress_by_stream",
                     after={"viewer_role": str(principal.role), "filters": table.filters.as_dict(),
                            "rows": len(table.rows)},
                     reason="Progress by stream exported as CSV")
