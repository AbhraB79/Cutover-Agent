"""FR-06/07/08: act on assignee replies. Deterministic: the LLM only classifies.

Two parts:
- decide(): a pure function from (reply, task snapshot, settings, classify) to a
  Decision. All rules live here and are unit-tested with a fake classifier. The
  LLM is called ONLY when the cheap safety checks pass (allow-listed sender,
  tagged task, sender is the assignee, task is in an actionable state).
- process_replies(): reads unprocessed inbound messages, calls decide(), then
  applies the decision in one transaction (interpretation row, status change,
  audit events, reserved notifications) and delivers the emails afterwards.

WHY one interpretations row per message (unique message_id): it is the "already
processed" marker. A restart or a UI button pressed during an agent tick can never
act on the same reply twice (golden rule 5).

WHY "On Hold - Manager" for anything doubtful: a wrong COMPLETED releases the
next cutover steps; a wrong hold costs the Cutover Manager one click (FR-08).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

from sqlalchemy import Engine, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from cutover.adapters.llm import LLMClient
from cutover.adapters.mail_base import InboundEmail, MailProvider, OutboundEmail
from cutover.adapters.plan_base import PlanSource
from cutover.clock import Clock
from cutover.config import Settings
from cutover.adapters.mail_parse import AUTO_REPLY
from cutover.db import (
    Interpretation,
    Message,
    Notification,
    Task,
    current_cycle_id,
    is_paused,
    record_event,
    to_naive_utc,
    utcnow_naive,
)
from cutover.engine import reply_emails
from cutover.engine.interpreter import ClassifierResult, evidence_ok
from cutover.engine.plan_sync import sync_task_to_plan
from cutover.engine.notifier import NoteKey, NotifyReport, deliver, notify_ready, prepare_notification
from cutover.engine.outbound_guard import is_allowlisted
from cutover.engine.status import (
    BLOCKED,
    COMPLETED,
    IN_PROGRESS,
    NOT_STARTED,
    ON_HOLD_MANAGER,
    READY_NOTIFIED,
    canonical,
)
from cutover.engine.summary import apply_summaries, auto_summary_ids, sync_summaries

log = logging.getLogger("cutover.handlers")
AGENT = "agent"

# Statuses in which an assignee's reply may change the task automatically.
ACTIONABLE = {READY_NOTIFIED, IN_PROGRESS, BLOCKED}


class Action(StrEnum):
    IGNORE = "IGNORE"                          # recorded only (auto-reply, sender not allow-listed)
    NO_ACTION = "NO_ACTION"                    # recorded only (task on hold/completed, manager's own mail)
    ESCALATE_UNMATCHED = "ESCALATE_UNMATCHED"  # no task: tell the manager
    HOLD = "HOLD"                              # On Hold - Manager + escalation (FR-08)
    COMPLETE = "COMPLETE"                      # FR-06
    BLOCK = "BLOCK"                            # FR-07
    HANDOVER_BACKUP = "HANDOVER_BACKUP"        # assignee unavailable -> backup
    PROGRESS = "PROGRESS"                      # In Progress, note in comments


@dataclass(frozen=True)
class ReplyIn:
    """The facts about a reply that the rules look at."""

    sender: str
    subject: str
    body: str
    tag_task_id: str | None
    auto_submitted: bool = False
    auto_kind: str | None = None  # 'auto_reply' = out-of-office (Phase 3b)
    spf: str | None = None
    dkim: str | None = None


@dataclass(frozen=True)
class TaskSnap:
    task_id: str
    name: str
    status: str
    primary_email: str | None
    backup_email: str | None
    backup_already_asked: bool = False  # a backup email for this task was already sent / queued
    auto_summary: bool = False  # Phase 12: completed by code from its children, never by a reply


@dataclass(frozen=True)
class Decision:
    action: Action
    reason: str
    result: ClassifierResult | None = None  # None = LLM not called
    evidence_ok: bool | None = None
    intent: str | None = None  # set by code when the LLM was not asked (out-of-office auto-reply)


def _lower(value: str | None) -> str:
    return (value or "").strip().lower()


def decide(msg: ReplyIn, task: TaskSnap | None, settings: Settings,
           classify: Callable[[], ClassifierResult]) -> Decision:
    """The reply-handling rules, in order. classify() is called at most once."""
    sender = _lower(msg.sender)
    manager = _lower(settings.cutover_manager_email)

    # 1-2. Never answer automatic mail; only allow-listed senders are processed (rule 8).
    # An out-of-office auto-reply is a fact about the assignee, handled by code (FR-04).
    if msg.auto_submitted:
        if msg.auto_kind == AUTO_REPLY:
            return _out_of_office(sender, task, settings)
        return Decision(Action.IGNORE, "automatic message (Auto-Submitted); never answered")
    if not is_allowlisted(sender, settings):
        return Decision(Action.IGNORE, f"sender {sender} is not in ALLOWLIST_EMAILS; not processed")

    is_assignee = task is not None and sender in {_lower(task.primary_email), _lower(task.backup_email)} - {""}
    is_manager = bool(manager) and sender == manager

    # 3. Which task? Only the [CUT:<ID>] tag decides; nothing is guessed.
    if task is None:
        if is_manager:
            return Decision(Action.NO_ACTION, "untagged message from the Cutover Manager; act in the UI")
        why = (f"unknown task ID {msg.tag_task_id} in the subject" if msg.tag_task_id
               else "no [CUT:<ID>] tag in the subject (or more than one task tagged)")
        return Decision(Action.ESCALATE_UNMATCHED, why)

    # 3b. An Auto summary task completes from its children only (Phase 12): a reply about it
    # changes nothing; the Cutover Manager is told (no action on ambiguity, rule 2).
    if task.auto_summary:
        if is_manager:
            return Decision(Action.NO_ACTION, f"{task.task_id} is an Auto summary task; use a status override to act")
        return Decision(Action.ESCALATE_UNMATCHED, f"{task.task_id} is an Auto summary task: it completes "
                                                   "automatically from its children; the reply changed nothing")

    # 4. Only the task's primary or backup assignee may report on it.
    if not is_assignee:
        if is_manager:
            return Decision(Action.NO_ACTION, "message from the Cutover Manager; use a status override to act")
        return Decision(Action.HOLD, f"sender {sender} is not the primary or backup assignee of {task.task_id}")

    # 5-6. Task state gates.
    status = canonical(task.status)
    if status in (ON_HOLD_MANAGER, COMPLETED):
        return Decision(Action.NO_ACTION, f"task is '{status}'; no automated action until the Cutover Manager "
                                          "changes it")
    if status == NOT_STARTED:
        return Decision(Action.HOLD, "reply for a task that is not ready yet (status Not Started)")
    if status not in ACTIONABLE:
        return Decision(Action.HOLD, f"task status '{task.status}' does not allow automated updates")

    # 7. Ask the LLM to read the reply. Any failure -> On Hold.
    result = classify()
    c = result.classification
    if result.error or c is None:
        return Decision(Action.HOLD, f"reply could not be classified: {result.error or 'no result'}", result)

    threshold = settings.confidence_threshold
    ev = evidence_ok(c.evidence_quote, msg.body)
    low = c.confidence < threshold

    # 8-12. Map the intent to an action.
    if c.intent == "COMPLETED":
        problems = []
        if low:
            problems.append(f"confidence {c.confidence:.2f} < {threshold:.2f}")
        if not ev:
            problems.append("quoted evidence not found in the reply")
        if _lower(msg.spf) != "pass" or _lower(msg.dkim) != "pass":
            problems.append(f"sender authentication not passed (SPF={msg.spf}, DKIM={msg.dkim})")
        if problems:
            return Decision(Action.HOLD, "completion not accepted automatically: " + "; ".join(problems), result, ev)
        return Decision(Action.COMPLETE, "assignee confirmed completion", result, ev)
    if c.intent == "BLOCKED":
        return Decision(Action.BLOCK, "assignee reported a problem", result, ev)
    if low:
        return Decision(Action.HOLD, f"{c.intent} with low confidence {c.confidence:.2f} < {threshold:.2f}",
                        result, ev)
    if c.intent == "UNAVAILABLE":
        backup = _lower(task.backup_email)
        if not backup:
            return Decision(Action.HOLD, "assignee unavailable and the task has no backup email", result, ev)
        if backup == sender:
            return Decision(Action.HOLD, "the backup assignee is unavailable too", result, ev)
        return Decision(Action.HANDOVER_BACKUP, "assignee unavailable; backup asked to take over", result, ev)
    if c.intent == "PROGRESS_UPDATE":
        return Decision(Action.PROGRESS, "assignee reported progress", result, ev)
    if c.intent == "QUESTION":
        return Decision(Action.HOLD, "assignee asked a question; a person must answer", result, ev)
    return Decision(Action.HOLD, "reply is unclear", result, ev)


def _out_of_office(sender: str, task: TaskSnap | None, settings: Settings) -> Decision:
    """FR-04 from an auto-reply: an UNAVAILABLE signal decided by code. The LLM never sees
    automatic mail, and nobody is ever answered: only the backup / manager are emailed."""
    unavailable = "UNAVAILABLE"
    if not is_allowlisted(sender, settings):
        return Decision(Action.IGNORE, f"automatic reply from {sender} (not in ALLOWLIST_EMAILS); not processed")
    if task is None:
        return Decision(Action.IGNORE, "out-of-office auto-reply without a known task; never answered")
    status = canonical(task.status)
    if status not in ACTIONABLE:
        return Decision(Action.NO_ACTION, f"out-of-office auto-reply; task is '{task.status}', nothing to do",
                        intent=unavailable)
    primary, backup = _lower(task.primary_email), _lower(task.backup_email)
    if sender == primary:
        if not backup or backup == primary:
            return Decision(Action.HOLD, "out-of-office auto-reply from the primary assignee and the task has no "
                                         "(other) backup email", intent=unavailable)
        if task.backup_already_asked:
            return Decision(Action.NO_ACTION, "out-of-office auto-reply from the primary assignee; the backup was "
                                              "already asked", intent=unavailable)
        return Decision(Action.HANDOVER_BACKUP, "out-of-office auto-reply from the primary assignee; backup asked "
                                                "to take over (FR-04)", intent=unavailable)
    if sender == backup:
        return Decision(Action.HOLD, "out-of-office auto-reply from the backup assignee", intent=unavailable)
    return Decision(Action.IGNORE, f"automatic reply from {sender}, who is not an assignee of {task.task_id}")


# --- applying decisions -------------------------------------------------------------


@dataclass
class ReplyReport:
    paused: bool = False
    processed: list[tuple[str | None, str]] = field(default_factory=list)  # (task_id, action)
    llm_calls: int = 0
    plan_errors: list[str] = field(default_factory=list)
    notify: NotifyReport = field(default_factory=NotifyReport)

    def anything_new(self) -> bool:
        return bool(self.processed or self.plan_errors or self.notify.anything_new())


def process_replies(engine: Engine, mailer: MailProvider, llm: LLMClient, settings: Settings, clock: Clock,
                    plan_source: PlanSource | None = None) -> ReplyReport:
    """One pass over unprocessed inbound replies. Safe to call every loop."""
    report = ReplyReport()
    with Session(engine) as s:
        if is_paused(s):  # golden rule 4: nothing at all while paused; replies wait
            report.paused = True
            return report
    _store_inbound(engine, mailer.fetch_new())

    with Session(engine) as s:  # only this test cycle's replies; old cycles' leftovers are never acted on
        done = select(Interpretation.message_id)
        pending = list(s.scalars(select(Message.id).where(
            Message.direction == "in", Message.cycle_id == current_cycle_id(s),
            Message.message_id.not_in(done)).order_by(Message.id)))

    completed_any = False
    for msg_pk in pending:
        action = _process_one(engine, mailer, llm, settings, clock, plan_source, msg_pk, report)
        completed_any |= action == Action.COMPLETE
        if report.paused or report.notify.paused or report.notify.auto_paused:
            break

    if completed_any:  # FR-06: tell the assignees of newly ready successors right away
        report.notify.merge(notify_ready(engine, mailer, settings, clock))
    return report


def _store_inbound(engine: Engine, emails: list[InboundEmail]) -> None:
    """Keep a local copy of each fetched message (the mock already stored its own)."""
    if not emails:
        return
    with Session(engine) as s, s.begin():
        known = set(s.scalars(select(Message.message_id).where(
            Message.message_id.in_([e.message_id for e in emails]))))
        for e in emails:
            if e.message_id in known:
                continue
            s.add(Message(direction="in", provider="imported", message_id=e.message_id, in_reply_to=e.in_reply_to,
                          from_addr=e.from_addr.strip().lower(), to_addr=e.to_addr, subject=e.subject, body=e.body,
                          task_id=e.task_id, auto_submitted=e.auto_submitted, auto_kind=e.auto_kind,
                          spf=e.spf, dkim=e.dkim,
                          fetched=True, real_utc=e.received, sim_utc=e.received))


def _snapshot(s: Session, msg: Message) -> tuple[ReplyIn, TaskSnap | None]:
    reply = ReplyIn(sender=msg.from_addr, subject=msg.subject, body=msg.body, tag_task_id=msg.task_id,
                    auto_submitted=msg.auto_submitted, auto_kind=msg.auto_kind, spf=msg.spf, dkim=msg.dkim)
    task = s.get(Task, msg.task_id) if msg.task_id else None
    if task is None or task.removed:
        return reply, None
    asked = s.scalar(select(Notification.id).where(
        Notification.cycle_id == current_cycle_id(s), Notification.task_id == task.task_id, Notification.kind.in_(_BACKUP_KINDS),
        Notification.state.in_(("sent", "reserved", "dry_run"))).limit(1)) is not None
    return reply, TaskSnap(task_id=task.task_id, name=task.name, status=task.status,
                           primary_email=task.primary_email, backup_email=task.backup_email,
                           backup_already_asked=asked, auto_summary=task.task_id in auto_summary_ids(s))


def _process_one(engine: Engine, mailer: MailProvider, llm: LLMClient, settings: Settings, clock: Clock,
                 plan_source: PlanSource | None, msg_pk: int, report: ReplyReport) -> Action | None:
    with Session(engine) as s:
        msg = s.get(Message, msg_pk)
        reply, snap = _snapshot(s, msg)

    def classify() -> ClassifierResult:
        report.llm_calls += 1
        return llm.classify_reply(task_id=snap.task_id, task_name=snap.name, subject=reply.subject, body=reply.body)

    decision = decide(reply, snap, settings, classify)  # LLM call (if any) happens outside the transaction

    sim = to_naive_utc(clock.now())
    to_send: list[tuple[int, OutboundEmail]] = []
    try:
        with Session(engine) as s, s.begin():
            if is_paused(s):  # paused while the LLM was reading: leave it for after resume
                report.paused = True
                return None
            msg = s.get(Message, msg_pk)
            task = s.get(Task, snap.task_id) if snap else None
            if task is not None and task.status != snap.status:
                # The Cutover Manager changed the task while we were reading the reply: their change wins.
                decision = Decision(Action.NO_ACTION, f"task status changed to '{task.status}' while the reply was "
                                    "being processed; nothing done", decision.result, decision.evidence_ok)
            interp = _interpretation(s, msg, snap, decision, sim)
            _apply(s, task, interp, decision, sim, clock, settings)
            summaries = apply_summaries(s, clock) if decision.action in _STATUS_ACTIONS else []
            to_send = _queue_emails(s, mailer, settings, clock, task, interp, msg, decision, sim, report)
            record_event(s, actor=AGENT, event_type="reply_processed", sim_utc=sim, entity_type="message",
                         entity_id=msg.message_id,
                         after={"task_id": interp.task_id, "decision": decision.action.value,
                                "intent": interp.intent, "confidence": interp.confidence,
                                "interpretation_id": interp.id},
                         reason=decision.reason)
    except IntegrityError:
        # Another process stored the interpretation first: it owns this reply.
        log.info("reply raced", extra={"fields": {"event": "reply_race", "message_pk": msg_pk}})
        return None

    for n_id, email in to_send:
        deliver(engine, mailer, clock, n_id, email, actor=AGENT, report=report.notify, settings=settings)

    if snap is not None and decision.action in _STATUS_ACTIONS:
        _sync_plan(engine, plan_source, snap.task_id, clock, report)
        report.plan_errors += sync_summaries(engine, plan_source, summaries, clock)

    report.processed.append((snap.task_id if snap else None, decision.action.value))
    log.info("reply processed", extra={"fields": {
        "event": "reply_processed", "task_id": snap.task_id if snap else None, "decision": decision.action.value,
        "intent": decision.result.classification.intent if decision.result and decision.result.classification
        else None}})
    return decision.action


# Emails that already asked the backup to take over: reply-driven handover and the FR-04 ladder step.
_BACKUP_KINDS = (reply_emails.KIND_BACKUP, "backup_escalation")
_STATUS_ACTIONS = {Action.COMPLETE, Action.BLOCK, Action.HOLD, Action.PROGRESS}


def _interpretation(s: Session, msg: Message, snap: TaskSnap | None, d: Decision, sim: datetime) -> Interpretation:
    r = d.result
    c = r.classification if r else None
    interp = Interpretation(
        message_id=msg.message_id, task_id=snap.task_id if snap else msg.task_id, sender=msg.from_addr,
        intent=c.intent if c else d.intent, confidence=c.confidence if c else None,
        summary=c.summary if c else ("out-of-office auto-reply (not read by the LLM)" if d.intent else None), evidence_quote=c.evidence_quote if c else None,
        issue_description=c.issue_description if c else None,
        suggested_support_team=c.suggested_support_team if c else None,
        available_from=c.available_from if c else None, evidence_ok=d.evidence_ok,
        model=r.model if r else None, input_tokens=r.input_tokens if r else None,
        output_tokens=r.output_tokens if r else None, error=r.error if r else None,
        decision=d.action.value, decision_reason=d.reason, real_utc=utcnow_naive(), sim_utc=sim)
    s.add(interp)
    s.flush()  # unique message_id -> IntegrityError here if another process won; also assigns interp.id
    return interp


def _note(task: Task, line: str, clock: Clock, settings: Settings) -> None:
    stamp = clock.now().astimezone(settings.tz).strftime("%Y-%m-%d %H:%M")
    entry = f"[{stamp} agent] {line}"
    task.comments = f"{task.comments}\n{entry}" if task.comments else entry


def _set_status(s: Session, task: Task, new: str, reason: str, sim: datetime, **extra) -> None:  # noqa: ANN003
    before = {"status": task.status, **{k: getattr(task, k) for k in extra}}
    task.status = new
    for k, v in extra.items():
        setattr(task, k, v)
    task.updated_utc = utcnow_naive()
    record_event(s, actor=AGENT, event_type="task_status_changed", sim_utc=sim, entity_type="task",
                 entity_id=task.task_id, before=before, after={"status": new, **extra}, reason=reason)


def _apply(s: Session, task: Task | None, interp: Interpretation, d: Decision, sim: datetime, clock: Clock,
           settings: Settings) -> None:
    """Task changes for the decision (inside the caller's transaction)."""
    if task is None:
        return
    reason = f"reply {interp.message_id}: {d.reason}"
    if d.action == Action.COMPLETE:
        _note(task, f"COMPLETED per reply from {interp.sender}: {interp.summary or ''}".strip(), clock, settings)
        _set_status(s, task, COMPLETED, reason, sim, percent_complete=100.0, actual_end_utc=sim)
    elif d.action == Action.BLOCK:
        _note(task, f"BLOCKED per reply from {interp.sender}: "
                    f"{interp.issue_description or interp.summary or 'no details'}", clock, settings)
        if task.status != BLOCKED:
            _set_status(s, task, BLOCKED, reason, sim)
    elif d.action == Action.PROGRESS:
        _note(task, f"Progress from {interp.sender}: {interp.summary or ''}".strip(), clock, settings)
        if task.status != IN_PROGRESS:
            # FR-11 forecast: the first move to In Progress is the task's actual start
            extra = {} if task.actual_start_utc else {"actual_start_utc": sim}
            _set_status(s, task, IN_PROGRESS, reason, sim, **extra)
    elif d.action == Action.HOLD:
        _set_status(s, task, ON_HOLD_MANAGER, reason, sim)


def _queue_emails(s: Session, mailer: MailProvider, settings: Settings, clock: Clock, task: Task | None,
                  interp: Interpretation, msg: Message, d: Decision, sim: datetime,
                  report: ReplyReport) -> list[tuple[int, OutboundEmail]]:
    """Decide recipients (deterministic) and reserve one notification per email."""
    manager = _lower(settings.cutover_manager_email)
    plan: list[tuple[str, str]] = []  # (kind, recipient)
    if d.action in (Action.HOLD, Action.ESCALATE_UNMATCHED):
        plan.append((reply_emails.KIND_ESCALATION, manager))
    elif d.action == Action.BLOCK:
        support, _ = reply_emails.support_target(s, task, interp.suggested_support_team)
        if support:
            plan.append((reply_emails.KIND_SUPPORT, support))
        plan.append((reply_emails.KIND_MANAGER_INFO, manager))
    elif d.action == Action.HANDOVER_BACKUP:
        plan.append((reply_emails.KIND_BACKUP, _lower(task.backup_email)))
        plan.append((reply_emails.KIND_MANAGER_INFO, manager))

    out: list[tuple[int, OutboundEmail]] = []
    for kind, recipient in plan:
        key = NoteKey(task_id=task.task_id if task else None, kind=kind, recipient=recipient,
                      sequence=interp.id, inbound_message_id=msg.message_id)
        email = reply_emails.render(kind, recipient, s=s, task=task, interp=interp, msg=msg, settings=settings)
        n_id = prepare_notification(s, mailer, settings, clock, key, lambda e=email: e, sim, report.notify)
        if n_id is not None:
            out.append((n_id, email))
    return out


def _sync_plan(engine: Engine, plan_source: PlanSource | None, task_id: str, clock: Clock,
               report: ReplyReport) -> None:
    if sync_task_to_plan(engine, plan_source, task_id, clock, actor=AGENT) is not None:
        report.plan_errors.append(task_id)


def run_now(engine: Engine, mailer: MailProvider, llm: LLMClient, settings: Settings, clock: Clock,
            plan_source: PlanSource | None, *, actor: str) -> ReplyReport:
    """Manual 'Process replies now' (UI): same rules as the loop, plus an audit event."""
    report = process_replies(engine, mailer, llm, settings, clock, plan_source)
    with Session(engine) as s, s.begin():
        record_event(s, actor=actor, event_type="replies_run_manual", sim_utc=to_naive_utc(clock.now()),
                     entity_type="control", entity_id="replies",
                     after={"paused": report.paused, "processed": report.processed, "llm_calls": report.llm_calls},
                     reason="manual run")
    return report
