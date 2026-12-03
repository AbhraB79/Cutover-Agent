"""Read-only questions about the cutover, shared by the dashboard (FR-13) and the
chatbot tools (FR-10, FR-12). Code computes every number; the LLM only phrases.

WHY one snapshot for both: the dashboard and the chatbot must never disagree.
Both call snapshot(), which reuses the same readiness (FR-02), status and
follow-up (FR-05) logic as the agent, then keeps only the rows the Principal may
see (engine.access). Nothing here writes; callers pass a read-only session.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, tzinfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from cutover.config import Settings
from cutover.db import Event, Task, is_paused
from cutover.engine import followups
from cutover.engine.access import Principal, visible_task_ids
from cutover.engine.readiness import evaluate, is_overdue
from cutover.engine.status import (
    BLOCKED,
    COMPLETED,
    IN_PROGRESS,
    NOT_STARTED,
    ON_HOLD_MANAGER,
    READY_NOTIFIED,
    canonical,
)
from cutover.engine.task_repo import load_task_views

# Display order of status groups (also the stacked-bar order on the dashboard).
GROUPS: tuple[str, ...] = ("completed", "in_progress", "ready", "waiting", "on_hold", "blocked")
GROUP_LABEL = {"completed": "Completed", "in_progress": "In Progress", "ready": "Ready", "waiting": "Waiting",
               "on_hold": "On Hold", "blocked": "Blocked"}
LADDER_STAGES: tuple[str, ...] = ("not started", "reminder 1", "reminder 2", "reminder 3+", "backup", "manager",
                                  "finished")


@dataclass(frozen=True)
class Blocker:
    task_id: str | None  # None = predecessor outside the viewer's scope (hidden)
    name: str | None
    status: str | None


@dataclass(frozen=True)
class TaskRow:
    task_id: str
    name: str
    phase: str | None
    stream: str | None
    system: str | None
    status: str
    group: str
    primary_email: str | None
    backup_email: str | None
    planned_start: datetime | None
    planned_end: datetime | None
    actual_end: datetime | None
    critical: bool
    overdue: bool
    minutes_late: int
    blockers: tuple[Blocker, ...]
    last_comment: str | None
    status_reason: str | None  # why it is Blocked / On Hold (latest status change reason)
    ladder_stage: str | None  # follow-up ladder (FR-05); None = not applicable
    next_followup: str | None
    next_followup_at: datetime | None


@dataclass
class Snapshot:
    now: datetime
    paused: bool
    principal: Principal
    rows: list[TaskRow] = field(default_factory=list)

    def by_id(self) -> dict[str, TaskRow]:
        return {r.task_id: r for r in self.rows}


def _aware(dt: datetime | None, tz: tzinfo) -> datetime | None:
    return dt.replace(tzinfo=UTC).astimezone(tz) if dt is not None else None


def _group(status: str, can_start: bool) -> str:
    c = canonical(status)
    return {COMPLETED: "completed", BLOCKED: "blocked", ON_HOLD_MANAGER: "on_hold", IN_PROGRESS: "in_progress",
            READY_NOTIFIED: "ready"}.get(c, "ready" if (c == NOT_STARTED and can_start) else "waiting")


def _last_line(text: str | None) -> str | None:
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    return lines[-1] if lines else None


def _status_reasons(s: Session, ids: set[str]) -> dict[str, tuple[str, str]]:
    """task_id -> (status it changed to, reason) of the most recent status change."""
    out: dict[str, tuple[str, str]] = {}
    for ev in s.scalars(select(Event).where(Event.event_type.in_(("task_status_changed", "task_status_override")),
                                            Event.entity_id.in_(ids)).order_by(Event.id)):
        after = json.loads(ev.after_json or "{}")
        out[ev.entity_id] = (after.get("status", ""), ev.reason or "")
    return out


def _ladder(f: followups.FollowupFacts, settings: Settings, overdue: bool) -> tuple[str | None, str | None,
                                                                                  datetime | None]:
    done = sorted(f.done, key=lambda d: d.fired_at)
    nxt = followups.upcoming(f, settings)
    eligible = followups.ineligible_reason(f) is None
    if done:
        last = done[-1]
        if last.step == followups.MANAGER:
            stage = "finished" if nxt is None else "manager"
        elif last.step == followups.BACKUP:
            stage = "backup"
        else:
            stage = f"reminder {last.number}" if last.number <= 2 else "reminder 3+"
    elif eligible and overdue:
        stage = "not started"
    else:
        return None, None, None
    if not eligible:
        return stage, None, None
    return stage, (f"{nxt.step} {nxt.number}" if nxt else None), (nxt.due_at if nxt else None)


def snapshot(s: Session, principal: Principal, now: datetime, settings: Settings) -> Snapshot:
    """Everything the viewer may see, computed with the agent's own rules."""
    tz = now.tzinfo or UTC
    paused = is_paused(s)
    visible = visible_task_ids(s, principal)
    views = load_task_views(s, tz)  # all tasks: readiness needs predecessors outside the scope too
    result = evaluate(views, now, paused=False)  # "could start" regardless of pause
    can_start = {t.task_id for t in result.ready + result.unassigned_ready}
    facts = followups.load_facts(s, tz)
    reasons = _status_reasons(s, visible)
    tasks = {t.task_id: t for t in s.scalars(select(Task).where(Task.task_id.in_(visible)))}

    snap = Snapshot(now=now, paused=paused, principal=principal)
    for tid, v in views.items():  # plan order
        if tid not in visible:
            continue
        t = tasks[tid]
        overdue = is_overdue(v, now)
        late = int((now - v.planned_end).total_seconds() // 60) if overdue else 0
        blockers = tuple(
            Blocker(p, views[p].name, views[p].status) if p in visible and p in views
            else Blocker(None, None, views[p].status if p in views else None)
            for p in v.predecessors if p not in views or canonical(views[p].status) != COMPLETED)
        changed_to, why = reasons.get(tid, ("", ""))
        stage, nxt, nxt_at = _ladder(facts[tid], settings, overdue) if tid in facts else (None, None, None)
        snap.rows.append(TaskRow(
            task_id=tid, name=v.name, phase=t.phase, stream=t.stream, system=t.system, status=v.status,
            group=_group(v.status, tid in can_start), primary_email=t.primary_email, backup_email=t.backup_email,
            planned_start=v.planned_start, planned_end=v.planned_end, actual_end=_aware(t.actual_end_utc, tz),
            critical=bool(t.critical), overdue=overdue, minutes_late=late, blockers=blockers,
            last_comment=_last_line(t.comments),
            status_reason=why if why and canonical(changed_to) == canonical(v.status) else None,
            ladder_stage=stage, next_followup=nxt, next_followup_at=nxt_at))
    return snap


# --- aggregations (pure: used by the dashboard and the progress_summary tool) ----------


def kpis(rows: list[TaskRow]) -> dict[str, int | float]:
    groups = Counter(r.group for r in rows)
    total = len(rows)
    return {
        "total": total,
        "completed": groups["completed"],
        "pct_complete": round(100 * groups["completed"] / total, 1) if total else 0.0,
        "ready": groups["ready"], "in_progress": groups["in_progress"], "waiting": groups["waiting"],
        "blocked": groups["blocked"], "on_hold": groups["on_hold"],
        "overdue": sum(r.overdue for r in rows),
        "critical_overdue": sum(r.overdue and r.critical for r in rows),
    }


def progress_by(rows: list[TaskRow], dim: str) -> list[dict]:
    """One dict per phase/stream: counts per status group, total and % complete. Plan order."""
    if dim not in ("phase", "stream"):
        raise ValueError("dim must be 'phase' or 'stream'")
    order: list[str] = []
    counts: dict[str, Counter] = {}
    for r in rows:
        key = (getattr(r, dim) or "(none)").strip() or "(none)"
        if key not in counts:
            order.append(key)
            counts[key] = Counter()
        counts[key][r.group] += 1
    out = []
    for key in order:
        c = counts[key]
        total = sum(c.values())
        out.append({dim: key, **{g: c[g] for g in GROUPS}, "total": total,
                    "pct_complete": round(100 * c["completed"] / total, 1) if total else 0.0})
    return out


def ladder_counts(rows: list[TaskRow]) -> dict[str, int]:
    c = Counter(r.ladder_stage for r in rows if r.ladder_stage)
    return {stage: c[stage] for stage in LADDER_STAGES}


def completion_curve(rows: list[TaskRow]) -> dict[str, list[tuple[datetime, int]]]:
    """Cumulative completed tasks over time: planned (by planned end) vs actual (by actual end)."""
    planned = sorted(r.planned_end for r in rows if r.planned_end)
    actual = sorted(r.actual_end for r in rows if r.actual_end and r.group == "completed")
    return {"planned": [(t, i + 1) for i, t in enumerate(planned)],
            "actual": [(t, i + 1) for i, t in enumerate(actual)]}
