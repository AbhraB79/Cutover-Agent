"""Emails caused by a reply (FR-06..08): escalation, support, backup handover, manager info.

Rendering is deterministic from stored rows (Task, Interpretation, inbound Message),
so the Cutover Manager's Resend re-creates exactly the same email later.

Plain text only. The original reply is quoted inside a clearly marked "untrusted"
block; plan and reply text are data, never markup (golden rule 3). Manager and
support emails carry NO [CUT:<ID>] tag: a reply to them must never be read as the
assignee's status. The backup handover DOES carry the tag, because the backup is
expected to answer with DONE / BLOCKED like an assignee.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from string import Template

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from cutover.adapters.mail_base import OutboundEmail, clean_header, task_tag
from cutover.config import Settings
from cutover.db import ChatPost, ChatReply, Interpretation, Message, Notification, Person, SupportTeam, Task

KIND_ESCALATION = "escalation"
KIND_SUPPORT = "support"
KIND_BACKUP = "backup_handover"
KIND_MANAGER_INFO = "manager_info"
KIND_TEAMS_UNAUTHORISED = "teams_unauthorised"  # Teams: a non-member posted in an agent chat (once per thread)
REPLY_KINDS = (KIND_ESCALATION, KIND_SUPPORT, KIND_BACKUP, KIND_MANAGER_INFO, KIND_TEAMS_UNAUTHORISED)

TEMPLATE_DIR = Path(__file__).resolve().parents[1] / "templates"
_TEMPLATES = {
    KIND_ESCALATION: "escalation.txt",
    KIND_SUPPORT: "support_blocked.txt",
    KIND_BACKUP: "backup_handover.txt",
    KIND_MANAGER_INFO: "manager_info.txt",
    KIND_TEAMS_UNAUTHORISED: "escalation.txt",
}


def support_target(s: Session, task: Task, suggested_team: str | None) -> tuple[str | None, str | None]:
    """(email, label) of the team to contact for a BLOCKED task, or (None, None).

    1. the task's own Support Team Email column;
    2. else the SupportTeams sheet entry whose key equals the LLM's suggestion
       (trimmed, case-insensitive). The LLM can only pick a key from OUR table;
       it can never supply an address.
    """
    if task.support_team_email:
        return task.support_team_email.strip().lower(), "support team"
    key = (suggested_team or "").strip()
    if key:
        row = s.scalars(select(SupportTeam).where(func.lower(SupportTeam.key) == key.lower())).first()
        if row is not None and row.email:
            return row.email.strip().lower(), row.key
    return None, None


def reading(interp: Interpretation) -> str:
    """One line describing what the LLM read (or why it was not asked)."""
    if interp.error:
        return f"could not classify ({interp.error})"
    if interp.intent is None:
        return "not classified (the agent did not send this reply to the LLM)"
    conf = f"{interp.confidence:.2f}" if interp.confidence is not None else "?"
    evidence = "" if interp.evidence_ok in (None, True) else " [quoted evidence NOT found in the reply]"
    return f"{interp.intent} (confidence {conf}): {interp.summary or ''}{evidence}"


def _when(dt: datetime | None, settings: Settings) -> str:
    if dt is None:
        return "not planned"
    return f"{dt.replace(tzinfo=UTC).astimezone(settings.tz):%Y-%m-%d %H:%M} ({settings.timezone})"


def _subject(settings: Settings, text: str) -> str:
    prefix = settings.email_subject_prefix.strip()
    return clean_header(f"{prefix} {text}".strip())


def render(kind: str, to: str, *, s: Session, task: Task | None, interp: Interpretation, msg,  # noqa: ANN001
           settings: Settings) -> OutboundEmail:
    """Build one reply-driven email. `to` is decided by handlers (deterministic code).

    msg: the email Message or the Teams reply (engine.handlers.InboundReply): from_addr, subject,
    body and message_id are all that is read."""
    task_line = f"{task.task_id} - {task.name}" if task else "(no task matched)"
    common = {
        "task_line": task_line,
        "task_id": task.task_id if task else "-",
        "task_name": task.name if task else "-",
        "status": task.status if task else "-",
        "sender": msg.from_addr,
        "reading": reading(interp),
        "orig_subject": msg.subject,
        "orig_body": msg.body,
    }
    tid = task.task_id if task else None

    if kind == KIND_ESCALATION:
        release = (f"No further automated action will be taken on {task.task_id} until you release it\n"
                   "(change its status on the Readiness page)." if task else
                   "The reply could not be matched to a task. Please follow up with the sender.")
        body = _fill(kind, **common, reason=interp.decision_reason or "-", release_line=release)
        subj = (f"ESCALATION - manual action needed: {task.task_id} {task.name}" if task
                else f"ESCALATION - unmatched reply from {msg.from_addr}")
    elif kind == KIND_TEAMS_UNAUTHORISED:
        body = _fill(kind, **common, reason=interp.decision_reason or "-",
                     release_line="Nothing was changed. Further posts by this person in this chat are recorded and "
                                  "audited without another email.")
        subj = (f"TEAMS - reply from someone not asked into the chat: {task.task_id} {task.name}" if task
                else f"TEAMS - reply from {msg.from_addr} in a chat the agent did not open")
    elif kind == KIND_SUPPORT:
        _, label = support_target(s, task, interp.suggested_support_team)
        body = _fill(kind, **common, team=label or "support team", system=task.system or "-",
                     phase=task.phase or "-", issue=interp.issue_description or interp.summary or "-")
        subj = f"BLOCKED cutover task {task.task_id}: {task.name}"
    elif kind == KIND_BACKUP:
        person = s.get(Person, to)
        when_back = (interp.available_from or "").strip()
        body = _fill(kind, **common, greeting=(person.name if person and person.name else to),
                     primary=msg.from_addr, available_clause=f" (back: {when_back})" if when_back else "",
                     system=task.system or "-", phase=task.phase or "-", stream=task.stream or "-",
                     planned_start=_when(task.planned_start_utc, settings),
                     planned_end=_when(task.planned_end_utc, settings),
                     comments=task.comments or "-", tag=task_tag(task.task_id))
        subj = f"{task_tag(task.task_id)} Backup needed: {task.name}"
    elif kind == KIND_MANAGER_INFO:
        headline, details, action = _manager_info_parts(s, task, interp)
        body = _fill(kind, **common, headline=headline, details=details, action=action)
        subj = f"INFO {task.task_id}: {headline}"
    else:
        raise ValueError(f"unknown reply email kind {kind!r}")

    return OutboundEmail(to=to, subject=_subject(settings, subj), body=body, task_id=tid,
                         in_reply_to=msg.message_id if kind == KIND_BACKUP else None)


def _manager_info_parts(s: Session, task: Task, interp: Interpretation) -> tuple[str, str, str]:
    if interp.decision == "BLOCK":
        email, label = support_target(s, task, interp.suggested_support_team)
        issue = interp.issue_description or interp.summary or "-"
        action = (f"status set to Blocked; {label} emailed ({email})." if email else
                  "status set to Blocked; NO support team found (no Support Team Email on the task and no "
                  "matching SupportTeams entry). Please contact the right team.")
        return "task reported BLOCKED", f"Issue:            {issue}\n", action
    if interp.decision == "HANDOVER_BACKUP":
        back = f"Back:             {interp.available_from}\n" if interp.available_from else ""
        return ("assignee unavailable, backup asked to take over", back,
                f"backup {task.backup_email} emailed with the task details; status unchanged.")
    return "reply processed", "", interp.decision_reason or "-"


def _fill(kind: str, **values: str) -> str:
    text = (TEMPLATE_DIR / _TEMPLATES[kind]).read_text(encoding="utf-8")
    return Template(text).substitute(**values)


def render_for_notification(s: Session, n: Notification, settings: Settings) -> OutboundEmail:
    """Re-render a stored reply-driven notification (sequence = interpretations.id; for a Teams
    non-member email the sequence is (thread, sender), so the reply is found by its message id)."""
    if n.kind == KIND_TEAMS_UNAUTHORISED:
        interp = s.scalars(select(Interpretation).where(Interpretation.message_id == n.inbound_message_id)).first()
    else:
        interp = s.get(Interpretation, n.sequence)
    msg = s.scalars(select(Message).where(Message.message_id == n.inbound_message_id)).first()
    if msg is None:  # a Teams reply: rebuilt from the agent's chat_replies copy
        from cutover.engine.handlers import TEAMS, InboundReply

        cr = s.scalars(select(ChatReply).where(ChatReply.message_id == n.inbound_message_id)).first()
        post = s.get(ChatPost, cr.chat_post_id) if cr and cr.chat_post_id else None
        msg = (InboundReply(TEAMS, cr.message_id, cr.sender, (post.topic if post else None) or "(Teams chat)",
                            cr.body, cr.task_id, thread=cr.chat_id) if cr else None)
    if interp is None or msg is None:
        raise ValueError("the reply behind this notification is no longer available")
    task = s.get(Task, n.task_id) if n.task_id else None
    return render(n.kind, n.recipient, s=s, task=task, interp=interp, msg=msg, settings=settings)
