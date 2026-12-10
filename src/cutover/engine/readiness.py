"""FR-02 readiness: which tasks may start now. Pure functions only.

A task is READY when all of these hold:
  1. its own status is 'Not Started' (and it is not quarantined or removed);
  2. every predecessor is 'Completed' (an unknown predecessor counts as NOT
     completed: when in doubt, wait);
  3. planned_start is missing or <= now;
  4. the global pause flag is off;
  5. it has a primary assignee email (otherwise it is 'unassigned_ready' for the
     Cutover Manager, because FR-03 could not email anyone);
  6. the release gates (gate_reasons) are open: the effective cutover start has been
     reached (fix-no-release-before-cutover-start; setting RELEASE_GATE_CUTOVER_START), and
     the plan's Reviewed value is Yes when the plan has that column (feat-review-gate;
     setting RELEASE_GATE_REVIEWED).
     The gate values are filled into TaskView by task_repo.load_task_views(settings), so
     the agent (notify_ready) and the categories (engine.categories.classify) read the
     SAME gate through gate_reasons() and can never disagree.

WHY pure: the agent loop, the UI and the tests all call the same functions with
an explicit 'now' and 'paused'. No hidden clock or DB reads means the result is
reproducible, and time travel in the UI is just a different 'now'.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime

from cutover.engine.status import COMPLETED, NOT_STARTED, is_status


@dataclass(frozen=True)
class TaskView:
    """The facts readiness needs about one task (built from the DB by task_repo)."""

    task_id: str
    name: str = ""
    status: str = NOT_STARTED
    planned_start: datetime | None = None  # timezone-aware
    planned_end: datetime | None = None
    primary_email: str | None = None
    predecessors: tuple[str, ...] = ()
    quarantined: bool = False
    quarantine_reason: str | None = None
    removed: bool = False
    sheet_row: int = 0  # plan order, for stable output
    auto_summary: bool = False  # Phase 12: completed by code from its children, never ready/overdue
    # Release gate: the effective cutover start while RELEASE_GATE_CUTOVER_START is on, else None (no gate)
    not_before: datetime | None = None
    # Review gate: Reviewed is not Yes while RELEASE_GATE_REVIEWED is on and the plan has the column
    awaiting_review: bool = False


@dataclass(frozen=True)
class Blocker:
    task_id: str
    status: str | None  # None = predecessor not found in the plan


@dataclass(frozen=True)
class WaitingItem:
    task_id: str
    name: str
    reasons: list[str]
    blockers: list[Blocker] = field(default_factory=list)
    starts_at: datetime | None = None


@dataclass(frozen=True)
class OverdueItem:
    task_id: str
    name: str
    status: str
    planned_end: datetime
    minutes_late: int


@dataclass
class ReadinessResult:
    ready: list[TaskView] = field(default_factory=list)
    unassigned_ready: list[TaskView] = field(default_factory=list)
    held_by_pause: list[TaskView] = field(default_factory=list)
    waiting: list[WaitingItem] = field(default_factory=list)
    overdue: list[OverdueItem] = field(default_factory=list)


@dataclass
class Release:
    """Successors that became ready because a task completed."""

    ready: list[TaskView] = field(default_factory=list)
    unassigned_ready: list[TaskView] = field(default_factory=list)


def blocking_predecessors(task: TaskView, tasks: Mapping[str, TaskView]) -> list[Blocker]:
    """Predecessors that are not Completed, in the order the plan lists them."""
    out: list[Blocker] = []
    for pid in task.predecessors:
        pred = tasks.get(pid)
        if pred is None:
            out.append(Blocker(pid, None))
        elif not is_status(pred.status, COMPLETED):
            out.append(Blocker(pid, pred.status))
    return out


CUTOVER_START_NOT_REACHED = "cutover start not reached"
AWAITING_REVIEW = "awaiting review"


def gate_reasons(task: TaskView, now: datetime) -> list[str]:
    """Release gates for a Not Started task. THE one place both readiness and the categories read them.
    WHY separate from the plan's own planned start: the cutover start holds EVERY task, also one with no
    planned start (undated plans) and one whose planned start is earlier."""
    reasons = []
    if task.not_before is not None and now < task.not_before:
        reasons.append(f"{CUTOVER_START_NOT_REACHED} (starts {task.not_before:%Y-%m-%d %H:%M})")
    if task.awaiting_review:
        reasons.append(AWAITING_REVIEW)
    return reasons


def readiness_reasons(task: TaskView, tasks: Mapping[str, TaskView], now: datetime) -> list[str]:
    """Why the task cannot start yet (ignoring pause and assignee). Empty = can start."""
    reasons: list[str] = []
    if task.removed:
        reasons.append("removed from the plan")
    if not is_status(task.status, NOT_STARTED):
        reasons.append(f"status is '{task.status}'")
    if task.quarantined:
        reasons.append(f"quarantined: {task.quarantine_reason or 'see import report'}")
    blockers = blocking_predecessors(task, tasks)
    if blockers:
        reasons.append("waiting on " + ", ".join(_blocker_text(b) for b in blockers))
    if task.planned_start is not None and task.planned_start > now:
        reasons.append(f"planned start {task.planned_start.isoformat()} not reached")
    reasons += gate_reasons(task, now)
    return reasons


def is_ready(task: TaskView, tasks: Mapping[str, TaskView], now: datetime, paused: bool) -> bool:
    return not paused and bool(task.primary_email) and not readiness_reasons(task, tasks, now)


def is_overdue(task: TaskView, now: datetime) -> bool:
    """Past planned end and not Completed. No planned end -> never overdue. Auto summary: never."""
    return (
        not task.removed
        and not task.auto_summary
        and task.planned_end is not None
        and now > task.planned_end
        and not is_status(task.status, COMPLETED)
    )


def evaluate(tasks: Mapping[str, TaskView], now: datetime, paused: bool) -> ReadinessResult:
    """Sort every task into ready / unassigned_ready / held_by_pause / waiting, plus overdue."""
    result = ReadinessResult()
    for task in _plan_order(tasks.values()):
        if task.removed or task.auto_summary:
            continue  # an Auto summary task is in no list: code completes it (engine.summary)
        if is_overdue(task, now):
            late = int((now - task.planned_end).total_seconds() // 60)
            result.overdue.append(OverdueItem(task.task_id, task.name, task.status, task.planned_end, late))
        if not is_status(task.status, NOT_STARTED):
            continue  # In Progress / Completed / Blocked / On Hold: not FR-02's business
        reasons = readiness_reasons(task, tasks, now)
        if reasons:
            starts_at = max((t for t in (task.planned_start, task.not_before) if t is not None and t > now),
                            default=None)
            result.waiting.append(WaitingItem(task.task_id, task.name, reasons,
                                              blocking_predecessors(task, tasks), starts_at))
        elif paused:
            result.held_by_pause.append(task)
        elif task.primary_email:
            result.ready.append(task)
        else:
            result.unassigned_ready.append(task)
    return result


def newly_ready_after(task_id: str, tasks: Mapping[str, TaskView], now: datetime, paused: bool) -> Release:
    """Successors of task_id that can start now. Pass 'tasks' with task_id already Completed."""
    release = Release()
    if paused:
        return release
    for succ in _plan_order(t for t in tasks.values() if task_id in t.predecessors):
        if succ.removed or succ.auto_summary or readiness_reasons(succ, tasks, now):
            continue
        (release.ready if succ.primary_email else release.unassigned_ready).append(succ)
    return release


def _plan_order(tasks: Iterable[TaskView]) -> list[TaskView]:
    return sorted(tasks, key=lambda t: (t.sheet_row, t.task_id))


def _blocker_text(b: Blocker) -> str:
    return f"{b.task_id} ({b.status})" if b.status is not None else f"{b.task_id} (not in plan)"
