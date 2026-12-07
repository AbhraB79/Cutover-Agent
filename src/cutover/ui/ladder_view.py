"""Per-task follow-up ladder view (FR-05 reminders, FR-04 backup, FR-11 escalation): read-only.

WHY a view model separate from the page: the Dashboard and the Readiness "Follow-ups" tab show
the same ladder, and the rules for each step's label (Done / Next / Pending / Skipped / Held)
must be testable without Streamlit. Nothing here decides anything: due times come from the
engine (followups.upcoming / projected_ladder), fired steps from the `followups` table and
not-delivered reasons from `notifications`. Email text (the `messages` table) is never read.

Access (golden rule 7): load_ladder() checks the task against visible_task_ids() itself, so a
page cannot show a ladder outside the viewer's scope even if it passed the wrong task id.
Escalation recipients above the backup (People sheet contacts) are shown as addresses only to
viewers who see everything (Cutover Manager, Leadership); other roles see the role name.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from cutover.config import Settings
from cutover.db import Followup, Notification, current_cycle_id
from cutover.engine import followups
from cutover.engine.access import AccessError, Principal, visible_task_ids
from cutover.engine.queries import TaskRow
from cutover.redact import redact

DONE, NEXT, PENDING, SKIPPED, HELD = "Done", "Next", "Pending", "Skipped", "Held"
DELIVERED = {"sent", "dry_run", "reserved"}
_ROLE_STEPS = {followups.WORKSTREAM_LEAD: "Workstream Lead", followups.MANAGER: "Cutover Manager",
               followups.LEADERSHIP: "Leadership"}  # recipients shown as a role to non-coordinators


@dataclass(frozen=True)
class FiredStep:
    """One fired step of the current episode, as stored (metadata only, no email text)."""

    step: str
    number: int
    fired_at: datetime  # aware
    recipient: str | None
    outcome: str
    reason: str | None
    delivery_note: str | None = None  # redacted notification reason (skipped / failed)


@dataclass(frozen=True)
class StepView:
    label: str  # "Reminder 1", "Backup", ...
    state: str  # Done | Next | Pending | Skipped | Held
    when: datetime | None  # sent / due / projected time (aware); None = unknown
    who: str | None  # recipient addresses or a role label
    note: str = ""


@dataclass(frozen=True)
class LadderView:
    task_id: str
    name: str
    status: str
    assignee: str
    planned_end: datetime | None
    planned_end_derived: bool
    minutes_late: int
    reply_delayed: bool
    reply_note: str
    paused: bool
    steps: tuple[StepView, ...]


def overdue_options(rows: list[TaskRow]) -> list[TaskRow]:
    """Overdue tasks only, most minutes late first. `rows` are already scoped to the viewer."""
    return sorted((r for r in rows if r.overdue), key=lambda r: (-r.minutes_late, r.task_id))


def _label(step: str, number: int) -> str:
    return f"Reminder {number}" if step == followups.REMINDER else followups.STEP_LABELS[step]


def _sequence(settings: Settings) -> list[tuple[str, int]]:
    return [(followups.REMINDER, k) for k in range(1, settings.max_reminders + 1)] + [
        (s, 1) for s in followups.ESCALATION_STEPS]


def _who(step: str, recipient: str | None, show_addresses: bool) -> str | None:
    if not recipient:
        return None
    if show_addresses or step not in _ROLE_STEPS:
        return recipient
    n = len([r for r in recipient.split(",") if r.strip()])
    return f"{_ROLE_STEPS[step]} ({n} {'person' if n == 1 else 'people'})"


def _planned(f: followups.FollowupFacts, step: str, number: int, settings: Settings) -> followups.PlannedStep | None:
    """What the engine would plan for this step (recipients, reason) once every earlier step has fired.

    WHY ask the engine with pretend-fired earlier steps: it keeps one source for who a step goes to
    and why nobody can be reached, instead of copying the recipient rules here.
    """
    seq = _sequence(settings)
    earlier = seq[:seq.index((step, number))]
    t = f.planned_end  # any time works: only recipients and the reason are used; set when eligible
    if t is None:
        return None
    pretend = tuple(followups.DoneStep(s, n, t, "sent") for s, n in earlier)
    return followups.upcoming(replace(f, done=pretend, last_reply_at=None), settings)


def _fired_view(fs: FiredStep, show_addresses: bool) -> StepView:
    label = _label(fs.step, fs.number)
    who = _who(fs.step, fs.recipient, show_addresses)
    if fs.outcome in DELIVERED:
        note = {"dry_run": "dry run (not really sent)", "reserved": "send not confirmed"}.get(fs.outcome, "")
        return StepView(label, DONE, fs.fired_at, who, note)
    if fs.outcome in ("no_backup", "no_contact"):
        return StepView(label, SKIPPED, fs.fired_at, None, f"no contact: {fs.reason or '-'}")
    why = fs.delivery_note or ("send failed" if fs.outcome == "failed" else "not delivered")
    return StepView(label, SKIPPED, fs.fired_at, who, f"{fs.outcome}: {why}")


def build_ladder(row: TaskRow, f: followups.FollowupFacts, fired: list[FiredStep], settings: Settings,
                 now: datetime, *, paused: bool, show_addresses: bool) -> LadderView:
    """The ladder of one task for its current episode (pure)."""
    tz = settings.tz
    by_key = {(x.step, x.number): x for x in fired}
    projected = {(i.step, i.number): i for i in followups.projected_ladder(f, settings)}
    why_not = followups.ineligible_reason(f)

    keys = _sequence(settings)
    keys += [k for k in sorted(by_key, key=lambda k: by_key[k].fired_at) if k not in keys]
    steps: list[StepView] = []
    for step, number in keys:
        if (step, number) in by_key:
            fs = by_key[(step, number)]
            steps.append(_fired_view(replace(fs, fired_at=fs.fired_at.astimezone(tz)), show_addresses))
            continue
        item = projected.get((step, number))
        when = item.when.astimezone(tz) if item else None
        plan = _planned(f, step, number, settings) if why_not is None else None
        who = _who(step, plan.recipient, show_addresses) if plan else None
        no_contact = plan is not None and not plan.recipients
        if paused:
            note = "Global pause is on" + (f"; no follow-ups: {why_not}" if why_not else "")
            steps.append(StepView(_label(step, number), HELD, when, who, note))
        elif why_not is not None:
            steps.append(StepView(_label(step, number), PENDING, None, None, f"time unknown: no follow-ups ({why_not})"))
        elif item is not None and item.state == "next":
            note = "due now" if item.when <= now else ""
            if no_contact:
                note = "; ".join(x for x in (note, f"no contact, will be skipped: {plan.reason}") if x)
            steps.append(StepView(_label(step, number), NEXT, when, who, note))
        else:
            note = f"no contact, will be skipped: {plan.reason}" if no_contact else ""
            steps.append(StepView(_label(step, number), PENDING, when, who, note))

    delayed, reply_note = False, "No"
    nxt = followups.upcoming(f, settings)
    if nxt is not None and f.last_reply_at is not None:
        base = followups.upcoming(replace(f, last_reply_at=None), settings)
        if base is not None and nxt.due_at > base.due_at:
            delayed = True
            fmt = "%Y-%m-%d %H:%M"
            reply_note = (f"Yes: assignee reply at {f.last_reply_at.astimezone(tz):{fmt}} moved "
                          f"{_label(nxt.step, nxt.number)} from {base.due_at.astimezone(tz):{fmt}} "
                          f"to {nxt.due_at.astimezone(tz):{fmt}}")

    assignee = row.primary_email or "unassigned"
    if row.backup_email:
        assignee += f" (backup {row.backup_email})"
    return LadderView(task_id=row.task_id, name=row.name, status=row.status, assignee=assignee,
                      planned_end=row.planned_end.astimezone(tz) if row.planned_end else None,
                      planned_end_derived=row.planned_end_derived, minutes_late=row.minutes_late,
                      reply_delayed=delayed, reply_note=reply_note, paused=paused, steps=tuple(steps))


def load_ladder(s: Session, principal: Principal, row: TaskRow, now: datetime, settings: Settings, *,
                paused: bool) -> LadderView:
    """Read the stored follow-up facts of one task the viewer may see. Raises AccessError otherwise."""
    if row.task_id not in visible_task_ids(s, principal):
        raise AccessError("task not in your view")
    tz = settings.tz
    f = followups.load_facts(s, tz, [row.task_id], settings=settings)[row.task_id]
    rows = list(s.scalars(select(Followup).where(Followup.cycle_id == current_cycle_id(s),  # Phase 11
                                                  Followup.task_id == row.task_id,
                                                  Followup.episode == f.episode)))
    note_ids = [r.notification_id for r in rows if r.notification_id and r.outcome in ("skipped", "failed")]
    notes = {n.id: n.reason for n in s.scalars(select(Notification).where(Notification.id.in_(note_ids)))} \
        if note_ids else {}
    fired = [FiredStep(r.step, r.number, r.fired_sim_utc.replace(tzinfo=UTC), r.recipient, r.outcome, r.reason,
                       redact(notes[r.notification_id]) if notes.get(r.notification_id) else None)
             for r in rows]
    return build_ladder(row, f, fired, settings, now, paused=paused, show_addresses=principal.sees_everything)
