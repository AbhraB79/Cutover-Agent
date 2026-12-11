"""Persist a plan import: tasks, task_deps, people, support_teams, report, audit.

Re-import rules (the agent will be changing task state between imports):
- tasks are matched by Task ID; plan-owned fields are refreshed;
- status / percent_complete / comments come from the plan ONLY when a task is
  created, afterwards the DB owns them (a stale Excel must not undo progress);
- tasks missing from the new plan are marked removed (never deleted: audit);
- task_deps, people and support_teams are derived data and fully replaced.
Every created/changed/removed task and the import itself is written to `events`.
The whole import is one transaction: all of it lands, or none of it.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from sqlalchemy import Engine, delete, select
from sqlalchemy.orm import Session

from cutover.adapters.plan_base import PlanSource
from cutover.clock import Clock
from cutover.config import Settings
from cutover.db import (
    Person,
    PlanImport,
    SupportTeam,
    Task,
    TaskDep,
    record_event,
    set_state,
    to_json,
    to_naive_utc,
    utcnow_naive,
)
from cutover.engine.plan_import import ImportReport, ImportResult, ParsedTask, ReportItem, build_plan

# Diffed and audited on re-import. sheet_row/row_no are refreshed silently: inserting
# one row in Excel would otherwise log a change for every task below it.
PLAN_FIELDS = (
    "name", "section", "system", "phase", "assigned_to", "backup", "primary_email",
    "backup_email", "support_team_email", "predecessors_raw", "planned_start_utc",
    "planned_end_utc", "duration_min", "stream", "team", "extra_teams", "plan",
    "critical", "quarantined", "quarantine_reason", "removed", "parent_id", "completion_mode",
    "review_status", "category",  # audited; review_status feeds ONLY the review gate (task_repo.release_gates)
)


# feat-review-gate: app_state key, "true" / "false" per import; missing (older database) = no review gate
REVIEWED_COLUMN_KEY = "plan_has_reviewed_column"


def validate_plan(source: PlanSource, settings: Settings) -> ImportReport:
    """Run all rules without touching the database (UI 'Validate only')."""
    return _build(source, settings).report


def preview_plan(source: PlanSource, settings: Settings) -> ImportResult:
    """All rules, the parsed tasks too, without touching the database (v0.24 Admin "Test source")."""
    return _build(source, settings)


def run_import(engine: Engine, source: PlanSource, settings: Settings, clock: Clock, actor: str) -> ImportReport:
    """Read, validate and persist the plan. Returns the (possibly failed) report."""
    result = _build(source, settings)
    with Session(engine) as s, s.begin():
        persist(s, result, clock, actor)
    return result.report


def _build(source: PlanSource, settings: Settings) -> ImportResult:
    return build_plan(source.load_tasks(), tz=settings.tz, day_hours=settings.day_hours,
                      strict=settings.import_strict)


def persist(s: Session, result: ImportResult, clock: Clock, actor: str) -> None:
    report = result.report
    stamp = _Stamp(real=utcnow_naive(), sim=to_naive_utc(clock.now()), actor=actor)

    if not report.ok:
        _save_report(s, report, stamp)
        stamp.event(s, "plan_import_failed", "plan", report.source, None,
                    {"counts": report.counts}, report.fatal)
        return

    existing = {t.task_id: t for t in s.scalars(select(Task))}
    seen: set[str] = set()
    for parsed in result.tasks:
        seen.add(parsed.task_id)
        fields = _plan_fields(parsed)
        row = existing.get(parsed.task_id)
        if row is None:
            s.add(Task(
                task_id=parsed.task_id, sheet_row=parsed.sheet_row, row_no=parsed.row_no, **fields,
                status=parsed.status, percent_complete=parsed.percent_complete, comments=parsed.comments,
                created_utc=stamp.real, updated_utc=stamp.real,
            ))
            stamp.event(s, "task_created", "task", parsed.task_id, None,
                        {**fields, "status": parsed.status}, "plan import")
            continue
        row.sheet_row, row.row_no = parsed.sheet_row, parsed.row_no
        before = {k: getattr(row, k) for k in PLAN_FIELDS if getattr(row, k) != fields[k]}
        if before:
            after = {k: fields[k] for k in before}
            for k, v in after.items():
                setattr(row, k, v)
            row.updated_utc = stamp.real
            stamp.event(s, "task_plan_updated", "task", parsed.task_id, before, after, "plan re-import")

    for task_id, row in existing.items():
        if task_id not in seen and not row.removed:
            row.removed = True
            row.updated_utc = stamp.real
            stamp.event(s, "task_removed", "task", task_id, {"removed": False}, {"removed": True},
                        "task no longer in plan")
            report.warnings.append(ReportItem("warning", "task_removed_from_plan",
                f"{task_id} is no longer in the plan; marked removed (kept for audit)", task_id=task_id))
    report.counts["warnings"] = len(report.warnings)
    s.flush()  # tasks must exist before the foreign keys in task_deps

    s.execute(delete(TaskDep))
    s.add_all(TaskDep(task_id=t, depends_on=d) for t, d in result.deps)
    s.execute(delete(Person))
    s.add_all(Person(email=p.email, name=p.name, manager_email=p.manager_email, level=p.level, role=p.role,
                     stream=p.stream)
              for p in result.people)
    s.execute(delete(SupportTeam))
    s.add_all(SupportTeam(key=t.key, email=t.email) for t in result.support_teams)

    # feat-review-gate: whether THIS plan has a Reviewed column (no column = the review gate never applies)
    set_state(s, REVIEWED_COLUMN_KEY, "true" if result.has_reviewed_column else "false")
    _save_report(s, report, stamp)
    stamp.event(s, "plan_imported", "plan", report.source, None, report.counts,
                f"strict={report.strict}")


def latest_import(s: Session) -> PlanImport | None:
    return s.scalars(select(PlanImport).order_by(PlanImport.id.desc()).limit(1)).first()


def report_of(imp: PlanImport) -> ImportReport:
    return ImportReport.from_dict(json.loads(imp.report_json))


def _plan_fields(t: ParsedTask) -> dict[str, Any]:
    return {
        "name": t.name,
        "section": t.section,
        "system": t.system,
        "phase": t.phase,
        "assigned_to": t.assigned_to,
        "backup": t.backup,
        "primary_email": t.primary_email,
        "backup_email": t.backup_email,
        "support_team_email": t.support_team_email,
        "predecessors_raw": ", ".join(t.predecessors) or None,
        "planned_start_utc": to_naive_utc(t.planned_start) if t.planned_start else None,
        "planned_end_utc": to_naive_utc(t.planned_end) if t.planned_end else None,
        "duration_min": t.duration_minutes,
        "stream": t.stream,
        "team": t.team,
        "extra_teams": "; ".join(t.extra_teams) or None,
        "plan": t.plan,
        "critical": t.critical,
        "quarantined": t.quarantined,
        "quarantine_reason": t.quarantine_reason,
        "removed": False,
        "parent_id": t.parent_id,
        "completion_mode": t.completion_mode,
        "review_status": t.review_status,
        "category": t.category,
    }


def _save_report(s: Session, report: ImportReport, stamp: _Stamp) -> None:
    s.add(PlanImport(real_utc=stamp.real, source=report.source, actor=stamp.actor, ok=report.ok,
                     strict=report.strict, report_json=to_json(report.to_dict())))


class _Stamp:
    """Who/when for every event written by one import."""

    def __init__(self, real: datetime, sim: datetime, actor: str) -> None:
        self.real, self.sim, self.actor = real, sim, actor

    def event(self, s: Session, event_type: str, entity_type: str, entity_id: str | None,
              before: Any, after: Any, reason: str | None) -> None:
        record_event(s, actor=self.actor, event_type=event_type, sim_utc=self.sim, real_utc=self.real,
                     entity_type=entity_type, entity_id=entity_id, before=before, after=after, reason=reason)
