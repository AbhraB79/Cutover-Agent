"""Simulated Inbox: one email (or reply) with what the page shows about it. Pure labelling, tested.

Every sent email (and dry-run copy) is linked to its notification row through
Notification.message_id; that row says WHAT it was (kind), its state and reason. Reminders
take their number from the follow-up step (followups.number). Inbound replies have no
notification: they are labelled "Reply from <sender>".
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from cutover.engine.followups import KIND_BY_STEP, LEADERSHIP, MANAGER, REMINDER, WORKSTREAM_LEAD
from cutover.engine.followups import BACKUP as LADDER_BACKUP

KIND_LABELS = {
    "ready": "First notification",
    KIND_BY_STEP[LADDER_BACKUP]: "Backup escalation",
    KIND_BY_STEP[WORKSTREAM_LEAD]: "Workstream Lead escalation",
    KIND_BY_STEP[MANAGER]: "Cutover Manager escalation",
    KIND_BY_STEP[LEADERSHIP]: "Leadership escalation",
    "escalation": "Escalation to Cutover Manager",
    "support": "Support request (blocked)",
    "backup_handover": "Backup handover",
    "manager_info": "Info to Cutover Manager",
    "dashboard_digest": "Dashboard digest",
    "teams_unauthorised": "Teams reply from a non-member",
}


@dataclass(frozen=True)
class MailItem:
    message_pk: int
    direction: str  # "out" | "in"
    task_id: str | None
    when: datetime  # naive UTC (simulated)
    label: str  # "First notification", "Reminder 2", "Reply from ..."
    sender: str
    recipient: str | None
    subject: str  # untrusted
    body: str  # untrusted
    provider: str
    dry_run: bool
    state: str | None = None  # from the notification row (None for replies / unlinked mail)
    reason: str | None = None


def mail_label(direction: str, kind: str | None, *, reminder_number: int | None = None, sender: str = "") -> str:
    """The kind label of one email; unknown kinds keep their raw name (never guessed)."""
    if direction == "in":
        return f"Reply from {sender}"
    if kind is None:
        return "Email"
    if kind == KIND_BY_STEP[REMINDER]:
        return f"Reminder {reminder_number}" if reminder_number else "Reminder"
    return KIND_LABELS.get(kind, kind)
