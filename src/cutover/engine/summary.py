"""Phase 12 summary tasks: an Auto summary task completes itself when all its children are done.

Code decides (golden rule 1); nobody is emailed. An Auto summary task is a task with
Completion Mode 'Auto' that at least one (non-removed) task names as its Parent Task ID.
It never becomes Ready, gets no reminders, escalations, overdue chats or digest lines;
readiness, follow-ups, Teams and the notifier all ask is_auto_summary / auto_summary_ids.

Rules (decide_summaries, pure; nested summaries are handled bottom-up in one pass):
- COMPLETE: every child is Completed, and the summary is not quarantined, not Completed
  and not 'On Hold - Manager' (that is the Cutover Manager's hold: no automated action).
  Actual end = the latest child actual end. Actor 'system:auto-complete', one audit event
  that lists the children.
- HOLD: the code completed it (auto_completed_sim_utc set) and a child is no longer
  Completed -> 'On Hold - Manager' with an audited reason. Never a silent revert, and a
  summary the Cutover Manager completed by hand is left alone (human control, rule 4).

WHY auto_completed_sim_utc and not the latest event: it is one column the pure rule can read,
and any other status change (override, reply) clears it.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from cutover.adapters.plan_base import PlanSource
from cutover.clock import Clock
from cutover.db import Task, record_event, to_naive_utc, utcnow_naive
from cutover.engine.status import COMPLETED, ON_HOLD_MANAGER, is_status

ACTOR = "system:auto-complete"
AUTO = "Auto"
COMPLETE, HOLD = "complete", "hold"


@dataclass(frozen=True)
class SummaryFacts:
    task_id: str
    status: str
    parent_id: str | None = None
    completion_mode: str = "Manual"
    quarantined: bool = False
    actual_end: datetime | None = None  # naive UTC, as stored
    auto_completed: bool = False
    sheet_row: int = 0


@dataclass(frozen=True)
class SummaryAction:
    kind: str  # COMPLETE | HOLD
    task_id: str
    children: tuple[str, ...]
    actual_end: datetime | None = None  # COMPLETE: latest child actual end
    reopened: tuple[str, ...] = ()  # HOLD: children no longer Completed


def children_of(facts: Mapping[str, SummaryFacts]) -> dict[str, list[str]]:
    """parent id -> child ids (plan order). Links to unknown/removed parents are ignored."""
    out: dict[str, list[str]] = defaultdict(list)
    for f in sorted(facts.values(), key=lambda f: (f.sheet_row, f.task_id)):
        if f.parent_id and f.parent_id in facts:
            out[f.parent_id].append(f.task_id)
    return out


def auto_ids(facts: Mapping[str, SummaryFacts]) -> set[str]:
    kids = children_of(facts)
    return {tid for tid, f in facts.items() if f.completion_mode == AUTO and kids.get(tid)}


def _post_order(facts: Mapping[str, SummaryFacts], kids: dict[str, list[str]]) -> list[str]:
    """Every child before its parent. The import rejects parent loops; 'seen' guards anyway."""
    out: list[str] = []
    seen: set[str] = set()
    for root in sorted(facts, key=lambda t: (facts[t].sheet_row, t)):
        stack = [(root, False)]
        while stack:
            tid, expanded = stack.pop()
            if expanded:
                out.append(tid)
                continue
            if tid in seen:
                continue
            seen.add(tid)
            stack.append((tid, True))
            stack.extend((c, False) for c in reversed(kids.get(tid, [])) if c not in seen)
    return out


def decide_summaries(facts: Mapping[str, SummaryFacts]) -> list[SummaryAction]:
    """What the code does to Auto summary tasks now. Idempotent: applied actions do not repeat."""
    kids = children_of(facts)
    autos = auto_ids(facts)
    status = {tid: f.status for tid, f in facts.items()}  # updated as we go: nested parents see it
    actions: list[SummaryAction] = []
    for tid in _post_order(facts, kids):
        if tid not in autos:
            continue
        f, children = facts[tid], tuple(kids[tid])
        open_kids = tuple(c for c in children if not is_status(status[c], COMPLETED))
        if is_status(status[tid], COMPLETED):
            if f.auto_completed and open_kids:
                actions.append(SummaryAction(HOLD, tid, children, reopened=open_kids))
                status[tid] = ON_HOLD_MANAGER
            continue
        if open_kids or f.quarantined or is_status(status[tid], ON_HOLD_MANAGER):
            continue
        ends = [facts[c].actual_end for c in children if facts[c].actual_end is not None]
        ends += [a.actual_end for a in actions if a.task_id in children and a.actual_end is not None]
        actions.append(SummaryAction(COMPLETE, tid, children, actual_end=max(ends) if ends else None))
        status[tid] = COMPLETED
    return actions


# --- DB glue --------------------------------------------------------------------------------


# v0.32: only the columns SummaryFacts needs. WHY: building a full Task object per row made this the main cost of
# every reply and every ready email at 4,000 tasks (docs/LOADTEST.md). Same rows (same WHERE), same values, read in
# the caller's session (autoflush: a pending change of the caller's own transaction is seen, as before); nothing is
# cached, so the set can never be stale. tests/test_summary_facts_equivalence.py pins it to the v0.28 loader.
_FACT_COLUMNS = (Task.task_id, Task.status, Task.parent_id, Task.completion_mode, Task.quarantined,
                 Task.actual_end_utc, Task.auto_completed_sim_utc, Task.sheet_row)


def load_summary_facts(s: Session) -> dict[str, SummaryFacts]:
    return {r.task_id: SummaryFacts(r.task_id, r.status, r.parent_id, r.completion_mode or "Manual",
                                    bool(r.quarantined), r.actual_end_utc, r.auto_completed_sim_utc is not None,
                                    r.sheet_row or 0)
            for r in s.execute(select(*_FACT_COLUMNS).where(Task.removed.is_(False)))}


def auto_summary_ids(s: Session) -> set[str]:
    """THE definition used everywhere: Completion Mode Auto and at least one non-removed child."""
    return auto_ids(load_summary_facts(s))


def apply_summaries(s: Session, clock: Clock) -> list[SummaryAction]:
    """Apply decide_summaries inside the caller's transaction (audited). Returns what changed."""
    actions = decide_summaries(load_summary_facts(s))
    if not actions:
        return []
    sim = to_naive_utc(clock.now())
    for a in actions:
        task = s.get(Task, a.task_id)
        before = {"status": task.status, "percent_complete": task.percent_complete}
        if a.kind == COMPLETE:
            end = a.actual_end or sim  # children completed without a recorded end: now
            task.status, task.percent_complete, task.actual_end_utc = COMPLETED, 100.0, end
            task.auto_completed_sim_utc = sim
            after = {"status": COMPLETED, "percent_complete": 100.0, "actual_end_utc": end,
                     "children": list(a.children)}
            reason = f"all {len(a.children)} child task(s) completed: {', '.join(a.children)}"
        else:
            task.status, task.auto_completed_sim_utc = ON_HOLD_MANAGER, None
            after = {"status": ON_HOLD_MANAGER, "children": list(a.children), "reopened": list(a.reopened)}
            reason = (f"child task(s) {', '.join(a.reopened)} left Completed after this summary task was "
                      "auto-completed; the Cutover Manager must review it (no automated action until released)")
        task.updated_utc = utcnow_naive()
        record_event(s, actor=ACTOR, event_type="task_status_changed", sim_utc=sim, entity_type="task",
                     entity_id=a.task_id, before=before, after=after, reason=reason)
    s.flush()
    return actions


def sync_summaries(engine: Engine, plan_source: PlanSource | None, actions: list[SummaryAction],
                   clock: Clock) -> list[str]:
    """Write the new statuses back to the plan (after commit). Returns task IDs that failed."""
    from cutover.engine.plan_sync import sync_task_to_plan

    return [a.task_id for a in actions
            if sync_task_to_plan(engine, plan_source, a.task_id, clock, actor=ACTOR) is not None]


def run_summaries(engine: Engine, clock: Clock, plan_source: PlanSource | None = None) -> list[SummaryAction]:
    """Agent tick step: evaluate every Auto summary task once (own transaction), then sync the plan."""
    with Session(engine) as s, s.begin():
        actions = apply_summaries(s, clock)
    sync_summaries(engine, plan_source, actions, clock)
    return actions
