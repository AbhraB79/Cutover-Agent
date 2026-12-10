"""Readiness categories (Phase 14): ONE classification used everywhere a task is counted or listed.

Readiness page tiles and tabs, Dashboard KPIs, charts and legends, the chat tools and the
dashboard digest email all call classify(); labels and descriptions come from here only, so
the wording is identical across the app.

Every task (except removed and Auto summary tasks) is in EXACTLY ONE category:
  Ready - Notified  status Ready - Notified or In Progress, or Not Started and ready to start
                    (pause off, has a primary email): the agent emails it on its next tick
  Waiting           Not Started; a predecessor is not Completed, or the planned start is in the future
  Blocked           status Blocked or On Hold - Manager, or QUARANTINED (plan error), or an unknown
                    status text (no action on ambiguity)
  Unassigned ready  Not Started, ready to start, but no primary email (pause off)
  Held by pause     Not Started, ready to start, but the global pause is on
  Completed         status Completed
So the six counts add up to the plan total minus removed and Auto summary tasks.
Overdue is an OVERLAY (planned end passed, not Completed) and may hold tasks of any category.

This module only CLASSIFIES. The agent still decides what to email with engine.readiness.evaluate()
(unchanged): a ready task that is not emailed yet is counted under Ready - Notified with the
note "email due on the next tick", and keeps its real status.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from cutover.engine.readiness import TaskView, blocking_predecessors, gate_reasons
from cutover.engine.status import (
    BLOCKED,
    COMPLETED,
    IN_PROGRESS,
    NOT_STARTED,
    ON_HOLD_MANAGER,
    READY_NOTIFIED,
    canonical,
)


class Category(StrEnum):
    READY_NOTIFIED = "ready_notified"
    WAITING = "waiting"
    BLOCKED = "blocked"
    UNASSIGNED = "unassigned"
    HELD = "held"
    COMPLETED = "completed"


ORDER: tuple[Category, ...] = (Category.READY_NOTIFIED, Category.WAITING, Category.BLOCKED, Category.UNASSIGNED,
                               Category.HELD, Category.COMPLETED)  # tiles and tabs
LABEL: dict[Category, str] = {
    Category.READY_NOTIFIED: "Ready - Notified",
    Category.WAITING: "Waiting",
    Category.BLOCKED: "Blocked",
    Category.UNASSIGNED: "Unassigned ready",
    Category.HELD: "Held by pause",
    Category.COMPLETED: "Completed",
}
DESCRIPTION: dict[Category, str] = {
    Category.READY_NOTIFIED: "The agent has emailed the assignee; waiting for their reply.",
    Category.WAITING: "Not started yet; one or more predecessor tasks are not completed, its planned start "
                      "time has not arrived, the cutover start has not been reached, or it is awaiting "
                      "review (Reviewed is not Yes).",
    Category.BLOCKED: "Marked Blocked by the assignee or Cutover Manager, On Hold - Manager, or quarantined because "
                      "of a plan error. The Cutover Manager can release it, except quarantined tasks, which need the "
                      "plan fixed.",
    Category.UNASSIGNED: "Ready to start but no assignee, so nobody can be emailed.",
    Category.HELD: "Ready, but the global pause is on, so the agent is not emailing.",
    Category.COMPLETED: "Finished: the assignee confirmed completion, the Cutover Manager set it, or all its child "
                        "tasks completed.",
}
# "Progress %" (share of tasks Completed) and the count "Completed" must differ at a glance: the old
# "Complete" tile was cut to "Com..." next to "Completed". ONE label for Dashboard, digest and chat.
PROGRESS_LABEL = "Progress %"
PROGRESS_DESCRIPTION = "Share of tasks Completed (Auto summary tasks excluded)."


def progress_text(pct: float) -> str:
    """'Progress 40%': the same wording in running text (digest subject and body)."""
    return f"{PROGRESS_LABEL.removesuffix(' %')} {pct:.0f}%"


OVERDUE_LABEL = "Overdue"
OVERDUE_DESCRIPTION = "Past its planned end and not completed; may also appear in another tab."
SUMMARY_LABEL = "Summary tasks"
SUMMARY_DESCRIPTION = ("Auto summary tasks: completed by the agent when all their child tasks are done; not counted "
                       "in the tiles.")

STATUS_DESCRIPTION: dict[str, str] = {
    NOT_STARTED: "Not emailed yet: waiting for predecessors or its start time, or about to be emailed.",
    READY_NOTIFIED: "The agent emailed the assignee and is waiting for their reply.",
    IN_PROGRESS: "The assignee reported progress; waiting for completion.",
    COMPLETED: "Done.",
    BLOCKED: "The assignee reported a problem, or the Cutover Manager set it to Blocked.",
    ON_HOLD_MANAGER: "Held for the Cutover Manager (unclear reply, unknown sender, manual hold): no automated action.",
}

QUARANTINE_REASON = ("Quarantined: plan error, see Plan & Validation. Fix the plan and reload; a status override "
                     "cannot release it.")
DUE_NEXT_TICK = "email due on the next tick"


@dataclass(frozen=True)
class Classified:
    category: Category
    note: str = ""  # why waiting / why blocked by code / "email due on the next tick"


def classify(task: TaskView, tasks: Mapping[str, TaskView], now: datetime, paused: bool) -> Classified:
    """THE category of one task. Pure; the same rules as engine.readiness (which still decides emails)."""
    status = canonical(task.status)
    if status == COMPLETED:
        return Classified(Category.COMPLETED)
    if task.quarantined:
        return Classified(Category.BLOCKED, QUARANTINE_REASON)
    if status in (BLOCKED, ON_HOLD_MANAGER):
        return Classified(Category.BLOCKED)
    if status in (READY_NOTIFIED, IN_PROGRESS):
        return Classified(Category.READY_NOTIFIED)
    if status != NOT_STARTED:  # unknown status text from the plan: no action on ambiguity
        return Classified(Category.BLOCKED, f"Unknown status '{task.status}': set a valid status")
    reasons = []
    blockers = blocking_predecessors(task, tasks)
    if blockers:
        reasons.append("waiting on " + ", ".join(b.task_id for b in blockers))
    if task.planned_start is not None and task.planned_start > now:
        reasons.append(f"planned start {task.planned_start:%Y-%m-%d %H:%M} not reached")
    reasons += gate_reasons(task, now)  # the release gates: the SAME helper the agent's readiness uses
    if reasons:
        return Classified(Category.WAITING, "; ".join(reasons))
    if paused:
        return Classified(Category.HELD)
    if not task.primary_email:
        return Classified(Category.UNASSIGNED, "no primary email")
    return Classified(Category.READY_NOTIFIED, DUE_NEXT_TICK)


def counts(categories: list[Category]) -> dict[Category, int]:
    """One count per category (all six present, zero included), in ORDER."""
    return {c: sum(x == c for x in categories) for c in ORDER}
