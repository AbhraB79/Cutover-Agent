"""Emails of the follow-up ladder: reminder, backup, Workstream Lead, Cutover Manager
and Leadership escalation (FR-05, FR-04, FR-11).

Rendered only from stored rows (Task, Followup, earlier Followups of the same
episode), so the Cutover Manager's Resend re-creates the email later. The schedule
forecast in escalations is recomputed for the step's FIRED (simulated) time from the
current task data, so a Resend shows the same instant, with today's facts.
Reminder and backup emails carry the [CUT:<ID>] tag so a "DONE" reply is handled
by the reply flow; escalations above the backup carry none (a manager's reply must
never be read as the assignee's status). Plan text is data, never markup.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from string import Template

from sqlalchemy import select
from sqlalchemy.orm import Session

from cutover.adapters.mail_base import OutboundEmail, clean_header, task_tag
from cutover.config import Settings
from cutover.db import Followup, Notification, Person, Task
from cutover.engine.forecast import CutoverForecast
from cutover.engine.followups import BACKUP, LEADERSHIP, MANAGER, REMINDER, STEP_LABELS, WORKSTREAM_LEAD
from cutover.engine.task_repo import compute_forecast

TEMPLATE_DIR = Path(__file__).resolve().parents[1] / "templates"
_TEMPLATES = {REMINDER: "reminder.txt", BACKUP: "backup_escalation.txt",
              WORKSTREAM_LEAD: "workstream_lead_escalation.txt", MANAGER: "manager_escalation.txt",
              LEADERSHIP: "leadership_escalation.txt"}


def local_time(dt: datetime | None, settings: Settings, with_tz: bool = True) -> str:
    if dt is None:
        return "not planned"
    text = f"{dt.replace(tzinfo=UTC).astimezone(settings.tz):%Y-%m-%d %H:%M}"
    return f"{text} ({settings.timezone})" if with_tz else text


def duration_text(minutes: int) -> str:
    hours, mins = divmod(abs(minutes), 60)
    text = f"{hours} h {mins} min" if hours else f"{mins} min"
    return f"-{text}" if minutes < 0 else text


def _late(planned_end: datetime | None, at: datetime) -> str:
    if planned_end is None:
        return "-"
    return duration_text(max(0, int((at - planned_end).total_seconds() // 60)))


def planned_end_of(task: Task, fc: CutoverForecast) -> tuple[datetime | None, bool]:
    """Naive-UTC planned end: the plan's, or derived from CUTOVER_START (second item True)."""
    if task.planned_end_utc is not None:
        return task.planned_end_utc, False
    tf = fc.tasks.get(task.task_id)
    if tf is None or tf.baseline_end is None:
        return None, False
    return tf.baseline_end.astimezone(UTC).replace(tzinfo=None), True


def forecast_text(fc: CutoverForecast, task_id: str, settings: Settings) -> str:
    """The FR-11 numbers for an escalation email (all computed in code, never by the LLM)."""
    def local(dt: datetime | None) -> str:
        return f"{dt.astimezone(settings.tz):%Y-%m-%d %H:%M}" if dt else "-"

    lines = []
    tf = fc.tasks.get(task_id)
    if tf is None or tf.cannot_forecast:
        lines.append(f"  This task:      cannot forecast ({tf.cannot_forecast if tf else 'unknown task'})")
    else:
        at_least = "at least " if tf.lower_bound else ""
        lines.append(f"  This task:      forecast finish {at_least}{local(tf.forecast_end)}, "
                     f"slip {duration_text(tf.slip_min)}"
                     f"{', ON THE CRITICAL PATH' if tf.on_critical_path else ''}"
                     f"{', marked critical in the plan' if tf.critical and not tf.on_critical_path else ''}")
    if fc.available:
        at_least = "at least " if fc.lower_bound else ""
        lines.append(f"  Cutover end:    planned {local(fc.planned_end)}, forecast {at_least}{local(fc.forecast_end)}"
                     f" (slip {duration_text(fc.slip_min)})")
        if fc.critical_path:
            lines.append(f"  Critical path:  {' -> '.join(fc.critical_path)}")
    else:
        lines.append("  Cutover end:    cannot forecast (see the dashboard for the reasons)")
    if fc.partial:
        lines.append(f"  Note:           {len(fc.cannot_forecast)} task(s) cannot be forecast; the forecast is partial")
    return "\n".join(lines)


def _greeting(s: Session, email: str | None) -> str:
    person = s.get(Person, (email or "").lower())
    return person.name if person and person.name else (email or "")


def _history(s: Session, f: Followup, settings: Settings) -> str:
    rows = s.scalars(select(Followup).where(Followup.cycle_id == f.cycle_id, Followup.task_id == f.task_id,
                                            Followup.episode == f.episode, Followup.id != f.id)
                     .order_by(Followup.fired_sim_utc, Followup.id))
    lines = []
    for r in rows:
        when = local_time(r.fired_sim_utc, settings, False)
        label = f"reminder {r.number}" if r.step == REMINDER else STEP_LABELS.get(r.step, r.step).lower()
        if r.outcome in ("no_backup", "no_contact"):
            lines.append(f"  - {when}  {label}: nobody to contact ({r.reason or r.outcome})")
        else:
            lines.append(f"  - {when}  {label} to {r.recipient}: {r.outcome}")
    return "\n".join(lines) or "  (none)"


def render(s: Session, f: Followup, settings: Settings, recipient: str | None = None) -> OutboundEmail:
    """The email for one fired follow-up step, to `recipient` (default: f.recipient)."""
    recipient = recipient or f.recipient
    task = s.get(Task, f.task_id)
    fired = f.fired_sim_utc.replace(tzinfo=UTC).astimezone(settings.tz)
    fc = compute_forecast(s, fired, settings)
    planned_end, derived = planned_end_of(task, fc)
    planned_text = local_time(planned_end, settings) + (" (derived from CUTOVER_START)" if derived else "")
    common = {
        "task_id": task.task_id, "task_name": task.name, "system": task.system or "-", "phase": task.phase or "-",
        "status": task.status, "planned_end": planned_text,
        "late": _late(planned_end, f.fired_sim_utc), "tag": task_tag(task.task_id),
    }
    escalation = {"primary": task.primary_email or "-", "backup": task.backup_email or "(none)",
                  "stream": task.stream or "-", "history": _history(s, f, settings),
                  "forecast": forecast_text(fc, task.task_id, settings),
                  "forecast_at": local_time(f.fired_sim_utc, settings),
                  "escalation_min": str(settings.escalation_step_min)}
    if f.step == REMINDER:
        last = f.number >= settings.max_reminders
        next_line = ("If it is still open after this reminder, your backup and then the Cutover Manager "
                     "will be contacted." if last else "")
        body = _fill(REMINDER, **common, greeting=_greeting(s, recipient), number=str(f.number),
                     max=str(settings.max_reminders), next_line=next_line)
        subject = f"{task_tag(task.task_id)} Reminder {f.number}: overdue task {task.name}"
    elif f.step == BACKUP:
        reminders = s.scalars(select(Followup).where(Followup.cycle_id == f.cycle_id, Followup.task_id == f.task_id,
                                                     Followup.episode == f.episode, Followup.step == REMINDER)).all()
        body = _fill(BACKUP, **common, greeting=_greeting(s, recipient), primary=task.primary_email or "-",
                     reminders=str(len(reminders)), escalation_min=str(settings.escalation_step_min))
        subject = f"{task_tag(task.task_id)} Backup needed: overdue task {task.name}"
    elif f.step == WORKSTREAM_LEAD:  # no [CUT:] tag on purpose from here up
        body = _fill(WORKSTREAM_LEAD, **common, **escalation, greeting=_greeting(s, recipient))
        subject = f"ESCALATION (Workstream Lead) - overdue task {task.task_id}: {task.name}"
    elif f.step == MANAGER:
        body = _fill(MANAGER, **common, **escalation)
        subject = f"ESCALATION - overdue task {task.task_id}: {task.name}"
    elif f.step == LEADERSHIP:
        body = _fill(LEADERSHIP, **common, **escalation, greeting=_greeting(s, recipient))
        slip = f", cutover forecast slip {duration_text(fc.slip_min)}" if fc.available else ""
        subject = f"LEADERSHIP ESCALATION - overdue task {task.task_id}: {task.name}{slip}"
    else:
        raise ValueError(f"unknown follow-up step {f.step!r}")
    prefix = settings.email_subject_prefix.strip()
    return OutboundEmail(to=recipient, subject=clean_header(f"{prefix} {subject}".strip()), body=body,
                         task_id=task.task_id)


def render_for_notification(s: Session, n: Notification, settings: Settings) -> OutboundEmail:
    """Re-render a stored follow-up notification (sequence = followups.id) for Resend."""
    f = s.get(Followup, n.sequence)
    if f is None:
        raise ValueError("the follow-up behind this notification is no longer available")
    return render(s, f, settings, recipient=n.recipient)


def _fill(step: str, **values: str) -> str:
    return Template((TEMPLATE_DIR / _TEMPLATES[step]).read_text(encoding="utf-8")).substitute(**values)
