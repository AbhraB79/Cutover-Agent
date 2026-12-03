"""Write a task's agent-owned fields (status, % complete, comments) back to the plan.

WHY one helper: reply handling (FR-06/07) and the Cutover Manager override (FR-09)
must update the plan the same way. The DB stays the source of truth: a failure
(file open in Excel, missing column) is audited and reported, never retried blindly.
"""

from __future__ import annotations

import logging

from sqlalchemy import Engine
from sqlalchemy.orm import Session

from cutover.adapters.plan_base import PlanSource
from cutover.clock import Clock
from cutover.db import Task, record_event, to_naive_utc
from cutover.redact import safe_error

log = logging.getLogger("cutover.plan_sync")


def sync_task_to_plan(engine: Engine, plan_source: PlanSource | None, task_id: str, clock: Clock,
                      *, actor: str) -> str | None:
    """Returns None on success (or when there is no plan source), else the error text."""
    if plan_source is None:
        return None
    with Session(engine) as s:
        task = s.get(Task, task_id)
        fields = {"status": task.status, "comments": task.comments}
        if task.percent_complete is not None:
            fields["percent_complete"] = task.percent_complete
    try:
        plan_source.update_task(task_id, fields)
    except Exception as exc:  # noqa: BLE001 - a plan problem must never stop the agent
        reason = safe_error(exc)
        with Session(engine) as s, s.begin():
            record_event(s, actor=actor, event_type="plan_update_failed", sim_utc=to_naive_utc(clock.now()),
                         entity_type="task", entity_id=task_id, after=fields, reason=reason)
        log.warning("plan update failed", extra={"fields": {"event": "plan_update_failed", "task_id": task_id,
                                                            "error": type(exc).__name__}})
        return reason
    path = getattr(plan_source, "path", None)
    if path is not None:  # our own write: the plan watcher must not re-import it
        from cutover.engine.plan_watch import remember_own_write

        remember_own_write(engine, path)
    with Session(engine) as s, s.begin():
        record_event(s, actor=actor, event_type="plan_updated", sim_utc=to_naive_utc(clock.now()),
                     entity_type="task", entity_id=task_id,
                     after={k: v for k, v in fields.items() if k != "comments"},
                     reason="status written back to the plan")
    return None
