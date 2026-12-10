"""DB glue for readiness: build TaskViews and apply Cutover Manager status overrides (FR-09).

Kept apart from engine/readiness.py so that module stays pure (no DB, no clock).

An override is the Cutover Manager's word: it also starts a new follow-up episode
(FR-05 ladder restarts if the task is still open and overdue), and Completed means
100 % with an actual end time, exactly like a completion reply.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from cutover.adapters.plan_base import PlanSource

from cutover.clock import Clock
from cutover.config import Settings
from cutover.db import Task, TaskDep, get_state, is_paused, record_event, to_naive_utc, utcnow_naive
from cutover.engine.cutover_start import effective_cutover_start
from cutover.engine.forecast import CutoverForecast, ForecastInput, forecast
from cutover.engine.plan_import import REVIEWED_YES
from cutover.engine.readiness import Release, TaskView, newly_ready_after
from cutover.engine.status import COMPLETED, IN_PROGRESS, canonical
from cutover.engine.summary import ACTOR as SUMMARY_ACTOR
from cutover.engine.summary import apply_summaries, auto_summary_ids


def _aware(dt: datetime | None, tz: tzinfo) -> datetime | None:
    """Stored naive UTC -> aware datetime in the plan timezone."""
    return dt.replace(tzinfo=UTC).astimezone(tz) if dt is not None else None


@dataclass(frozen=True)
class ReleaseGates:
    """The release gates as values (fix-no-release-before-cutover-start). None = that gate is off."""

    not_before: datetime | None = None  # the effective cutover start while RELEASE_GATE_CUTOVER_START is on
    # feat-review-gate: Task IDs whose Reviewed is not Yes, while RELEASE_GATE_REVIEWED is on AND the last
    # imported plan has a Reviewed column; None = no review gate
    unreviewed: frozenset[str] | None = None


def release_gates(session: Session, settings: Settings) -> ReleaseGates:
    """THE one place the gate settings are read, and the ONLY reader of the plan's Reviewed value.
    No effective cutover start = no start gate; no Reviewed column in the plan (or an older database
    without the app_state key) = no review gate: an old plan layout must never stall."""
    from cutover.engine.plan_store import REVIEWED_COLUMN_KEY  # local: plan_store imports engine modules

    start = effective_cutover_start(session, settings)[0] if settings.release_gate_cutover_start else None
    unreviewed = None
    if settings.release_gate_reviewed and get_state(session, REVIEWED_COLUMN_KEY) == "true":
        unreviewed = frozenset(session.scalars(select(Task.task_id).where(
            Task.removed.is_(False), Task.review_status != REVIEWED_YES)))
    return ReleaseGates(not_before=start, unreviewed=unreviewed)


def load_task_views(session: Session, tz: tzinfo, settings: Settings) -> dict[str, TaskView]:
    """All non-removed tasks with their predecessors (in plan order), with the release gates filled in.
    settings is REQUIRED on purpose: a caller that forgot it would silently release before the cutover start."""
    gates = release_gates(session, settings)
    preds: dict[str, list[str]] = defaultdict(list)
    for dep in session.scalars(select(TaskDep)):
        preds[dep.task_id].append(dep.depends_on)

    tasks = list(session.scalars(select(Task).where(Task.removed.is_(False))))
    order = {t.task_id: t.sheet_row or 0 for t in tasks}
    autos = auto_summary_ids(session)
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
            auto_summary=t.task_id in autos,
            not_before=gates.not_before,
            # an Auto summary task is never emailed, so the review gate is not about it
            awaiting_review=gates.unreviewed is not None and t.task_id in gates.unreviewed
            and t.task_id not in autos,
        )
    return out


def set_task_status(
    session: Session, task_id: str, new_status: str, reason: str, *, actor: str, clock: Clock, settings: Settings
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
    task.auto_completed_sim_utc = None  # the Cutover Manager's word now, not the code's (Phase 12)
    task.followup_episode = (task.followup_episode or 0) + 1
    if status == COMPLETED:
        task.percent_complete = 100.0
        task.actual_end_utc = sim
    started = status == IN_PROGRESS and task.actual_start_utc is None  # FR-11: first start only
    if started:
        task.actual_start_utc = sim
    task.updated_utc = utcnow_naive()
    after = {"status": status, "percent_complete": task.percent_complete, "followup_episode": task.followup_episode}
    if status == COMPLETED:
        after["actual_end_utc"] = sim
    if started:
        after["actual_start_utc"] = sim
    record_event(session, actor=actor, event_type="task_status_override", sim_utc=sim,
                 entity_type="task", entity_id=task_id, before=before, after=after, reason=reason.strip())
    session.flush()
    apply_summaries(session, clock)  # Phase 12: parents complete (or go on hold) in the same transaction

    if status != COMPLETED:
        return Release()
    views = load_task_views(session, now.tzinfo or UTC, settings)  # Clock.now() is always aware
    return newly_ready_after(task_id, views, now, paused=is_paused(session))


def override_status(engine: Engine, plan_source: PlanSource | None, task_id: str, new_status: str, reason: str,
                    *, actor: str, clock: Clock, settings: Settings) -> tuple[Release, str | None]:
    """set_task_status in its own transaction, then write the result to the plan.

    Returns (released successors, plan error text or None). Successors are emailed by
    the agent's next tick (notify_ready), with all the usual safety checks.
    """
    from cutover.engine.plan_sync import sync_task_to_plan

    with Session(engine) as s, s.begin():
        task = s.get(Task, task_id)
        unchanged = task is not None and not task.removed and task.status == canonical(new_status)
        before = {sid: s.get(Task, sid).status for sid in auto_summary_ids(s)}
        release = set_task_status(s, task_id, new_status, reason, actor=actor, clock=clock, settings=settings)
        changed = [sid for sid, st in before.items() if sid != task_id and s.get(Task, sid).status != st]
    if unchanged:
        return release, None
    err = sync_task_to_plan(engine, plan_source, task_id, clock, actor=actor)
    for sid in changed:  # auto-completed / held summary tasks: same write-back as the task itself
        sync_task_to_plan(engine, plan_source, sid, clock, actor=SUMMARY_ACTOR)
    return release, err


def load_forecast_inputs(session: Session, tz: tzinfo, settings: Settings) -> list[ForecastInput]:
    """ForecastInput for every non-removed task (same predecessor view as readiness). The release gates
    are not read here: the forecast anchors on the cutover start itself (forecast.py)."""
    views = load_task_views(session, tz, settings)
    tasks = {t.task_id: t for t in session.scalars(select(Task).where(Task.removed.is_(False)))}
    children: dict[str, list[str]] = defaultdict(list)
    for v in views.values():  # plan order
        parent = tasks[v.task_id].parent_id
        if parent in views and views[parent].auto_summary:
            children[parent].append(v.task_id)
    return [
        ForecastInput(
            task_id=v.task_id, name=v.name, status=v.status, predecessors=v.predecessors,
            duration_min=tasks[v.task_id].duration_min, planned_start=v.planned_start, planned_end=v.planned_end,
            actual_start=_aware(tasks[v.task_id].actual_start_utc, tz),
            actual_end=_aware(tasks[v.task_id].actual_end_utc, tz), critical_flag=bool(tasks[v.task_id].critical),
            quarantined=v.quarantined, quarantine_reason=v.quarantine_reason, sheet_row=v.sheet_row,
            auto_summary=v.auto_summary, children=tuple(children.get(v.task_id, ())))
        for v in views.values()
    ]


def compute_forecast(session: Session, now: datetime, settings: Settings) -> CutoverForecast:
    """FR-11 forecast of the whole cutover at `now` (simulated time), from the DB."""
    return forecast(load_forecast_inputs(session, now.tzinfo or settings.tz, settings), now,
                    cutover_start=effective_cutover_start(session, settings)[0],
                    min_remaining_min=settings.forecast_min_remaining_min,
                    slip_threshold_min=settings.forecast_slip_threshold_min)
