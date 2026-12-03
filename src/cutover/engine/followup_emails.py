"""Emails of the follow-up ladder: reminder, backup escalation, manager escalation.

Rendered only from stored rows (Task, Followup, earlier Followups of the same
episode), so the Cutover Manager's Resend re-creates the same email later.
Reminder and backup emails carry the [CUT:<ID>] tag so a "DONE" reply is handled
by the reply flow; the manager escalation carries none (a manager's reply must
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
from cutover.engine.followups import BACKUP, MANAGER, REMINDER

TEMPLATE_DIR = Path(__file__).resolve().parents[1] / "templates"
_TEMPLATES = {REMINDER: "reminder.txt", BACKUP: "backup_escalation.txt", MANAGER: "manager_escalation.txt"}


def _local(dt: datetime | None, settings: Settings, with_tz: bool = True) -> str:
    if dt is None:
        return "not planned"
    text = f"{dt.replace(tzinfo=UTC).astimezone(settings.tz):%Y-%m-%d %H:%M}"
    return f"{text} ({settings.timezone})" if with_tz else text


def _late(task: Task, at: datetime) -> str:
    if task.planned_end_utc is None:
        return "-"
    minutes = max(0, int((at - task.planned_end_utc).total_seconds() // 60))
    hours, mins = divmod(minutes, 60)
    return f"{hours} h {mins} min" if hours else f"{mins} min"


def _greeting(s: Session, email: str | None) -> str:
    person = s.get(Person, (email or "").lower())
    return person.name if person and person.name else (email or "")


def _history(s: Session, f: Followup, settings: Settings) -> str:
    rows = s.scalars(select(Followup).where(Followup.task_id == f.task_id, Followup.episode == f.episode,
                                            Followup.id != f.id).order_by(Followup.fired_sim_utc, Followup.id))
    lines = []
    for r in rows:
        if r.outcome == "no_backup":
            lines.append(f"  - {_local(r.fired_sim_utc, settings, False)}  backup: no backup assignee in the plan")
        else:
            label = f"reminder {r.number}" if r.step == REMINDER else r.step
            lines.append(f"  - {_local(r.fired_sim_utc, settings, False)}  {label} to {r.recipient}: {r.outcome}")
    return "\n".join(lines) or "  (none)"


def render(s: Session, f: Followup, settings: Settings) -> OutboundEmail:
    """The email for one fired follow-up step (f.recipient must be set)."""
    task = s.get(Task, f.task_id)
    common = {
        "task_id": task.task_id, "task_name": task.name, "system": task.system or "-", "phase": task.phase or "-",
        "status": task.status, "planned_end": _local(task.planned_end_utc, settings),
        "late": _late(task, f.fired_sim_utc), "tag": task_tag(task.task_id),
    }
    if f.step == REMINDER:
        last = f.number >= settings.max_reminders
        next_line = ("If it is still open after this reminder, your backup and then the Cutover Manager "
                     "will be contacted." if last else "")
        body = _fill(REMINDER, **common, greeting=_greeting(s, f.recipient), number=str(f.number),
                     max=str(settings.max_reminders), next_line=next_line)
        subject = f"{task_tag(task.task_id)} Reminder {f.number}: overdue task {task.name}"
    elif f.step == BACKUP:
        reminders = s.scalars(select(Followup).where(Followup.task_id == f.task_id, Followup.episode == f.episode,
                                                     Followup.step == REMINDER)).all()
        body = _fill(BACKUP, **common, greeting=_greeting(s, f.recipient), primary=task.primary_email or "-",
                     reminders=str(len(reminders)), escalation_min=str(settings.escalation_step_min))
        subject = f"{task_tag(task.task_id)} Backup needed: overdue task {task.name}"
    elif f.step == MANAGER:
        body = _fill(MANAGER, **common, primary=task.primary_email or "-", backup=task.backup_email or "(none)",
                     history=_history(s, f, settings))
        subject = f"ESCALATION - overdue task {task.task_id}: {task.name}"  # no [CUT:] tag on purpose
    else:
        raise ValueError(f"unknown follow-up step {f.step!r}")
    prefix = settings.email_subject_prefix.strip()
    return OutboundEmail(to=f.recipient, subject=clean_header(f"{prefix} {subject}".strip()), body=body,
                         task_id=task.task_id)


def render_for_notification(s: Session, n: Notification, settings: Settings) -> OutboundEmail:
    """Re-render a stored follow-up notification (sequence = followups.id) for Resend."""
    f = s.get(Followup, n.sequence)
    if f is None:
        raise ValueError("the follow-up behind this notification is no longer available")
    return render(s, f, settings)


def _fill(step: str, **values: str) -> str:
    return Template((TEMPLATE_DIR / _TEMPLATES[step]).read_text(encoding="utf-8")).substitute(**values)
