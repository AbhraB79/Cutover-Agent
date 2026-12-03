"""DB glue for readiness: build TaskViews and apply Cutover Manager status overrides (FR-09).

Kept apart from engine/readiness.py so that module stays pure (no DB, no clock).

An override is the Cutover Manager's word: it also starts a new follow-up episode
(FR-05 ladder restarts if the task is still open and overdue), and Completed means
100 % with an actual end time, exactly like a completion reply.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime, tzinfo

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from cutover.adapters.plan_base import PlanSource

from cutover.clock import Clock
from cutover.db import Task, TaskDep, is_paused, record_event, to_naive_utc, utcnow_naive
from cutover.engine.readiness import Release, TaskView, newly_ready_after
from cutover.engine.status import COMPLETED, canonical


def _aware(dt: datetime | None, tz: tzinfo) -> datetime | None:
    """Stored naive UTC -> aware datetime in the plan timezone."""
    return dt.replace(tzinfo=UTC).astimezone(tz) if dt is not None else None


def load_task_views(session: Session, tz: tzinfo) -> dict[str, TaskView]:
    """All non-removed tasks with their predecessors (in plan order)."""
    preds: dict[str, list[str]] = defaultdict(list)
    for dep in session.scalars(select(TaskDep)):
        preds[dep.task_id].append(dep.depends_on)

    tasks = list(session.scalars(select(Task).where(Task.removed.is_(False))))
    order = {t.task_id: t.sheet_row or 0 for t in tasks}
    out: dict[str, TaskView] = {}
    for t in tasks:
        raw = [p.strip() for p in (t.predecessors_raw or "").split(",") if p.strip()]
        # keep the plan's predecessor order; deps table is the source of truth for which exist
        known = preds.get(t.task_id, [])
        ordered = [p for p in raw if p in known] + sorted(p for p in known if p not in raw)
        out[t.task_id] = TaskView(
            task_id=t.task_id,
            name=t.name,
            status=t.status,
            planned_start=_aware(t.planned_start_utc, tz),
            planned_end=_aware(t.planned_end_utc, tz),
            primary_email=t.primary_email,
            predecessors=tuple(ordered),
            quarantined=t.quarantined,
            quarantine_reason=t.quarantine_reason,
            removed=t.removed,
            sheet_row=order[t.task_id],
        )
    return out


def set_task_status(
    session: Session, task_id: str, new_status: str, reason: str, *, actor: str, clock: Clock
) -> Release:
    """Cutover Manager override of a task's status (audited). Caller commits.

    Returns the successors released when the new status is Completed (empty otherwise).
    """
    status = canonical(new_status)
    if status is None:
        raise ValueError(f"unknown status {new_status!r}")
    if not reason or not reason.strip():
        raise ValueError("a reason is required for a status override")
    task = session.get(Task, task_id)
    if task is None or task.removed:
        raise KeyError(task_id)
    if task.status == status:
        return Release()

    now = clock.now()
    sim = to_naive_utc(now)
    before = {"status": task.status, "percent_complete": task.percent_complete,
              "followup_episode": task.followup_episode or 0}
    task.status = status
    task.followup_episode = (task.followup_episode or 0) + 1
    if status == COMPLETED:
        task.percent_complete = 100.0
        task.actual_end_utc = sim
    task.updated_utc = utcnow_naive()
    after = {"status": status, "percent_complete": task.percent_complete, "followup_episode": task.followup_episode}
    if status == COMPLETED:
        after["actual_end_utc"] = sim
    record_event(session, actor=actor, event_type="task_status_override", sim_utc=sim,
                 entity_type="task", entity_id=task_id, before=before, after=after, reason=reason.strip())
    session.flush()

    if status != COMPLETED:
        return Release()
    views = load_task_views(session, now.tzinfo or UTC)  # Clock.now() is always aware
    return newly_ready_after(task_id, views, now, paused=is_paused(session))


def override_status(engine: Engine, plan_source: PlanSource | None, task_id: str, new_status: str, reason: str,
                    *, actor: str, clock: Clock) -> tuple[Release, str | None]:
    """set_task_status in its own transaction, then write the result to the plan.

    Returns (released successors, plan error text or None). Successors are emailed by
    the agent's next tick (notify_ready), with all the usual safety checks.
    """
    from cutover.engine.plan_sync import sync_task_to_plan

    with Session(engine) as s, s.begin():
        task = s.get(Task, task_id)
        unchanged = task is not None and not task.removed and task.status == canonical(new_status)
        release = set_task_status(s, task_id, new_status, reason, actor=actor, clock=clock)
    if unchanged:
        return release, None
    return release, sync_task_to_plan(engine, plan_source, task_id, clock, actor=actor)
