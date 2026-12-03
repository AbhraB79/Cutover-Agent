"""FR-03: email the primary assignee of every READY task, exactly once.

Order of checks for each ready task (from engine.readiness):
  1. global pause            -> nothing at all is sent
  2. existing notification   -> sent / reserved / failed: never again automatically
  3. ALLOWLIST_EMAILS        -> otherwise 'skipped' (logged once, may upgrade later)
  4. real providers only: DRY_RUN -> one stored 'dry_run' copy per key, task unchanged;
     then send_guard (pause, clock offset, allow-list, hourly cap -> auto-pause)
  5. reserve (commit) -> send -> mark sent, task 'Ready - Notified', audit events

WHY reserve before sending: if the process dies after the provider accepted
the mail but before we recorded it, a restart finds the 'reserved' row and does
NOT send again (at-most-once, golden rule 5). The Cutover Manager can Resend.

prepare_notification() and deliver() are shared with reply handling
(engine/handlers.py): escalations, support and backup emails pass exactly the
same pause / allow-list / DRY_RUN / send-guard checks as ready notifications.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, timedelta
from functools import cache
from pathlib import Path
from string import Template

from sqlalchemy import Engine, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from cutover.adapters.mail_base import MailProvider, OutboundEmail, clean_header, task_tag
from cutover.adapters.mail_mock import AGENT_ADDRESS, new_message_id
from cutover.clock import Clock
from cutover.config import Settings
from cutover.db import (
    ChatPost,
    Message,
    Notification,
    Person,
    Task,
    TaskDep,
    is_paused,
    record_event,
    set_paused,
    to_naive_utc,
    utcnow_naive,
)
from cutover.engine import reply_emails
from cutover.engine.readiness import evaluate
from cutover.redact import safe_error
from cutover.engine.outbound_guard import check_at_send, clock_offset
from cutover.engine.send_guard import check_real_send, is_allowlisted
from cutover.engine.status import NOT_STARTED, READY_NOTIFIED, is_status
from cutover.engine.task_repo import load_task_views

log = logging.getLogger("cutover.notifier")

KIND_READY = "ready"
AGENT = "agent"
TEMPLATE_DIR = Path(__file__).resolve().parents[1] / "templates"

# Notification states
RESERVED, SENT, FAILED, SKIPPED, DRY_RUN = "reserved", "sent", "failed", "skipped", "dry_run"
FINAL_STATES = {RESERVED, SENT, FAILED}  # never retried automatically
RESENDABLE = {RESERVED, FAILED}


@dataclass(frozen=True)
class NoteKey:
    """The idempotency key of one notification (uq_notification_key) plus its origin."""

    task_id: str | None
    kind: str
    recipient: str
    sequence: int = 1
    inbound_message_id: str | None = None  # the reply that caused it (reply-driven kinds)

    @property
    def label(self) -> str:
        return self.task_id or "(no task)"


@dataclass
class NotifyReport:
    paused: bool = False
    auto_paused: bool = False
    sent: list[str] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)  # (task_id, reason), newly recorded
    dry_run: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    flagged_reserved: list[str] = field(default_factory=list)  # need the Cutover Manager

    def anything_new(self) -> bool:
        return bool(self.sent or self.skipped or self.dry_run or self.failed or self.auto_paused)

    def merge(self, other: NotifyReport) -> None:
        self.paused |= other.paused
        self.auto_paused |= other.auto_paused
        self.sent += other.sent
        self.skipped += other.skipped
        self.dry_run += other.dry_run
        self.failed += other.failed


# --- rendering ------------------------------------------------------------------


def render_ready_email(task: Task, predecessors: list[Task], settings: Settings,
                       recipient_name: str | None = None) -> OutboundEmail:
    """Plain-text email from templates/notify_ready.txt. Plan text is data, not markup.

    recipient_name comes from the People sheet (matched by email); without it we greet
    by email address, never by a guessed name.
    """
    def when(dt) -> str:
        if dt is None:
            return "not planned"
        local = dt.replace(tzinfo=UTC).astimezone(settings.tz)
        return f"{local:%Y-%m-%d %H:%M} ({settings.timezone})"

    pred_lines = "\n".join(f"  - {p.task_id} - {p.name}" for p in predecessors) or "  (none)"
    body = Template((TEMPLATE_DIR / "notify_ready.txt").read_text(encoding="utf-8")).substitute(
        greeting_name=(recipient_name or "").strip() or (task.primary_email or "").lower(),
        start_clause=("its planned start has been reached" if task.planned_start_utc is not None
                      else "it has no planned start time"),
        task_id=task.task_id,
        task_name=task.name,
        system=task.system or "-",
        phase=task.phase or "-",
        stream=task.stream or "-",
        planned_start=when(task.planned_start_utc),
        planned_end=when(task.planned_end_utc),
        predecessors=pred_lines,
        comments=task.comments or "-",
        tag=task_tag(task.task_id),
    )
    # One space after the prefix whatever its whitespace: docker compose strips the
    # trailing space of EMAIL_SUBJECT_PREFIX="[PoC] " from .env.
    prefix = settings.email_subject_prefix.strip()
    subject = clean_header(f"{prefix} {task_tag(task.task_id)} Action required: {task.name}".lstrip())
    return OutboundEmail(to=(task.primary_email or "").lower(), subject=subject, body=body, task_id=task.task_id)


def _email_for(s: Session, task: Task, settings: Settings) -> OutboundEmail:
    pred_ids = [d.depends_on for d in s.scalars(select(TaskDep).where(TaskDep.task_id == task.task_id))]
    order = {p: i for i, p in enumerate((task.predecessors_raw or "").split(", "))}
    preds = sorted((s.get(Task, p) for p in pred_ids), key=lambda t: order.get(t.task_id, 999))
    person = s.get(Person, (task.primary_email or "").lower())
    return render_ready_email(task, preds, settings, recipient_name=person.name if person else None)


# --- main entry -------------------------------------------------------------------


def notify_ready(engine: Engine, provider: MailProvider, settings: Settings, clock: Clock) -> NotifyReport:
    """One pass: notify every ready task that has not been notified. Safe to call every loop."""
    report = NotifyReport()
    now = clock.now()
    with Session(engine) as s:
        if is_paused(s):
            report.paused = True
            return report
        ready = evaluate(load_task_views(s, now.tzinfo), now, paused=False).ready
        report.flagged_reserved = list(s.scalars(
            select(Notification.task_id).where(Notification.state == RESERVED).order_by(Notification.id)))

    for view in ready:
        _notify_one(engine, provider, settings, clock, view.task_id, view.primary_email.lower(), report)
        if report.paused or report.auto_paused:
            break
    return report


def _notify_one(engine: Engine, provider: MailProvider, settings: Settings, clock: Clock,
                task_id: str, recipient: str, report: NotifyReport) -> None:
    sim = to_naive_utc(clock.now())
    try:
        prepared = _prepare(engine, provider, settings, clock, task_id, recipient, sim, report)
    except IntegrityError:
        # Another process (agent loop vs. UI button) created the same notification key
        # first. The unique key did its job: back off, never send twice.
        log.info("notification raced", extra={"fields": {"event": "notification_race", "task_id": task_id}})
        return
    if prepared is not None:
        n_id, email = prepared
        deliver(engine, provider, clock, n_id, email, actor=AGENT, report=report, settings=settings)


def _prepare(engine: Engine, provider: MailProvider, settings: Settings, clock: Clock, task_id: str,
             recipient: str, sim, report: NotifyReport) -> tuple[int, OutboundEmail] | None:
    """All checks + reservation in one transaction. Returns what to send, or None."""
    with Session(engine) as s, s.begin():
        if is_paused(s):  # someone paused while we were looping
            report.paused = True
            return None
        key = NoteKey(task_id=task_id, kind=KIND_READY, recipient=recipient)
        render = cache(lambda: _email_for(s, s.get(Task, task_id), settings))
        n_id = prepare_notification(s, provider, settings, clock, key, render, sim, report)
        return None if n_id is None else (n_id, render())


def find_notification(s: Session, key: NoteKey) -> Notification | None:
    task_cond = Notification.task_id.is_(None) if key.task_id is None else Notification.task_id == key.task_id
    return s.scalars(select(Notification).where(
        task_cond, Notification.kind == key.kind, Notification.recipient == key.recipient,
        Notification.sequence == key.sequence)).one_or_none()


def prepare_notification(s: Session, provider: MailProvider, settings: Settings, clock: Clock, key: NoteKey,
                         render, sim, report: NotifyReport) -> int | None:  # noqa: ANN001 - render: () -> OutboundEmail
    """Checks + reservation inside the caller's transaction (the caller checked the pause flag).

    Returns the reserved notification id to deliver after commit, or None when nothing
    must be sent now (already handled, skipped, dry run, guard refused, auto-paused).
    render is only called when an email is actually needed.
    """
    n = find_notification(s, key)
    if n is not None and n.state in FINAL_STATES:
        return None

    if not key.recipient:
        _skip(s, n, key, "no recipient address (for the Cutover Manager: set CUTOVER_MANAGER_EMAIL)", sim, report)
        return None
    if not is_allowlisted(key.recipient, settings):
        _skip(s, n, key, "recipient not in ALLOWLIST_EMAILS; not sent", sim, report)
        return None

    if provider.is_real:
        if settings.dry_run:
            if n is None or n.state != DRY_RUN:
                _dry_run(s, n, key, provider, render(), sim, report)
            return None
        decision = check_real_send(key.recipient, settings=settings, paused=False,
                                   clock_offset=clock_offset(clock), sent_last_hour=_sent_last_hour(s, provider))
        if decision.auto_pause:
            set_paused(s, True, actor=AGENT, reason=decision.reason, sim_utc=sim)
            log.warning("auto-paused", extra={"fields": {"event": "auto_pause", "reason": decision.reason}})
            report.auto_paused = True
            return None
        if not decision.allowed:
            _skip(s, n, key, decision.reason, sim, report)
            return None

    return _reserve(s, n, key, provider).id


def run_now(engine: Engine, provider: MailProvider, settings: Settings, clock: Clock, *, actor: str) -> NotifyReport:
    """Manual 'Run notifier now' (Cutover Manager): same rules as the agent loop, plus
    an audit event saying who triggered it and what happened."""
    report = notify_ready(engine, provider, settings, clock)
    with Session(engine) as s, s.begin():
        record_event(s, actor=actor, event_type="notifier_run_manual", sim_utc=to_naive_utc(clock.now()),
                     entity_type="control", entity_id="notifier",
                     after={"paused": report.paused, "sent": report.sent,
                            "skipped": [t for t, _ in report.skipped], "dry_run": report.dry_run,
                            "failed": report.failed, "auto_paused": report.auto_paused},
                     reason="manual run")
    return report


def resend_notification(engine: Engine, provider: MailProvider, settings: Settings, clock: Clock,
                        notification_id: int, *, actor: str, reason: str) -> str:
    """Cutover Manager action for a 'reserved' (crashed mid-send) or 'failed' row."""
    if not reason or not reason.strip():
        raise ValueError("a reason is required to resend")
    sim = to_naive_utc(clock.now())
    with Session(engine) as s, s.begin():
        n = s.get(Notification, notification_id)
        if n is None:
            raise KeyError(notification_id)
        if n.state not in RESENDABLE:
            raise ValueError(f"only reserved or failed notifications can be resent (this one is '{n.state}')")
        if is_paused(s):
            raise ValueError("the agent is paused; resume before resending")
        if not is_allowlisted(n.recipient, settings):
            raise ValueError("recipient not in ALLOWLIST_EMAILS")
        if provider.is_real:
            decision = check_real_send(n.recipient, settings=settings, paused=False,
                                       clock_offset=clock_offset(clock), sent_last_hour=_sent_last_hour(s, provider))
            if not decision.allowed:
                raise ValueError(f"refused by send guard: {decision.reason}")
        email = render_notification(s, n, settings)
        record_event(s, actor=actor, event_type="notification_resend", sim_utc=sim, entity_type="notification",
                     entity_id=n.task_id, before={"state": n.state, "notification_id": n.id},
                     after={"state": RESERVED}, reason=reason.strip())
        n.state, n.reason, n.provider, n.updated_utc = RESERVED, None, provider.name, utcnow_naive()
    report = NotifyReport()
    mid = deliver(engine, provider, clock, notification_id, email, actor=actor, report=report, settings=settings)
    if mid is None:
        raise RuntimeError("resend failed; see the notification reason")
    return mid


def render_notification(s: Session, n: Notification, settings: Settings) -> OutboundEmail:
    """Re-create the email of an existing notification (used by Resend)."""
    if n.kind == KIND_READY:
        return _email_for(s, s.get(Task, n.task_id), settings)
    from cutover.engine import followup_emails  # local: followups imports this module
    from cutover.engine.followups import FOLLOWUP_KINDS

    if n.kind in FOLLOWUP_KINDS:  # incl. workstream_lead_escalation / leadership_escalation (FR-11)
        return followup_emails.render_for_notification(s, n, settings)
    if n.kind == "dashboard_digest":  # FR-13: the stored point-in-time report
        from cutover.engine import dashboard_email

        return dashboard_email.render_for_notification(s, n)
    return reply_emails.render_for_notification(s, n, settings)


# --- steps --------------------------------------------------------------------------


def _reserve(s: Session, n: Notification | None, key: NoteKey, provider: MailProvider) -> Notification:
    now = utcnow_naive()
    if n is None:
        n = Notification(task_id=key.task_id, kind=key.kind, recipient=key.recipient, sequence=key.sequence,
                         state=RESERVED, provider=provider.name, inbound_message_id=key.inbound_message_id,
                         created_utc=now, updated_utc=now)
        s.add(n)
    else:
        n.state, n.reason, n.provider, n.updated_utc = RESERVED, None, provider.name, now
    s.flush()
    return n


def deliver(engine: Engine, provider: MailProvider, clock: Clock, n_id: int, email: OutboundEmail,
             *, actor: str, report: NotifyReport, settings: Settings) -> str | None:
    """Send a reserved notification and record the outcome. Returns the message id or None."""
    sim = to_naive_utc(clock.now())
    with Session(engine) as s, s.begin():  # OutboundGuard: last check right before the provider call
        n = s.get(Notification, n_id)
        refused = (check_at_send(s, is_real=provider.is_real, recipients=[n.recipient], settings=settings,
                                 clock=clock) if n is not None else "notification row missing")
        if refused is not None and n is not None:
            n.state, n.reason, n.updated_utc = SKIPPED, f"not sent: {refused}", utcnow_naive()
            record_event(s, actor=actor, event_type="notification_skipped", sim_utc=sim, entity_type="notification",
                         entity_id=n.task_id, after={"recipient": n.recipient, "kind": n.kind, "state": SKIPPED},
                         reason=n.reason)
    if refused is not None:
        log.warning("send refused at send time", extra={"fields": {"event": "send_refused",
                                                                   "task_id": email.task_id, "reason": refused}})
        report.paused |= refused.startswith("global pause")
        report.skipped.append((email.task_id or "(no task)", refused))
        return None
    try:
        mid = provider.send(email)
    except Exception as exc:  # provider error: we believe nothing was sent; do not retry automatically
        with Session(engine) as s, s.begin():
            n = s.get(Notification, n_id)
            n.state, n.reason, n.updated_utc = FAILED, safe_error(exc), utcnow_naive()
            record_event(s, actor=actor, event_type="notification_failed", sim_utc=sim, entity_type="notification",
                         entity_id=n.task_id, after={"state": FAILED, "recipient": n.recipient}, reason=n.reason)
        log.error("notification failed", extra={"fields": {"event": "notification_failed", "task_id": email.task_id,
                                                           "error": type(exc).__name__}})
        report.failed.append(email.task_id or "(no task)")
        return None

    with Session(engine) as s, s.begin():
        n = s.get(Notification, n_id)
        n.state, n.message_id, n.reason, n.updated_utc = SENT, mid, None, utcnow_naive()
        if provider.is_real:  # local copy; the mock stored its own
            s.add(_message_copy(email, provider, mid, sim, dry_run=False))
        record_event(s, actor=actor, event_type="notification_sent", sim_utc=sim, entity_type="notification",
                     entity_id=n.task_id, after={"recipient": n.recipient, "kind": n.kind, "message_id": mid,
                                                 "provider": provider.name})
        task = s.get(Task, n.task_id) if n.kind == KIND_READY else None
        if task is not None and task.ready_notified_sim_utc is None:
            task.ready_notified_sim_utc = sim  # FR-05 follow-ups count from here (simulated time)
        if task is not None and is_status(task.status, NOT_STARTED):
            record_event(s, actor=actor, event_type="task_status_changed", sim_utc=sim, entity_type="task",
                         entity_id=task.task_id, before={"status": task.status},
                         after={"status": READY_NOTIFIED}, reason="ready notification sent")
            task.status, task.updated_utc = READY_NOTIFIED, utcnow_naive()
    log.info("notification sent", extra={"fields": {"event": "notification_sent", "task_id": email.task_id,
                                                    "provider": provider.name}})
    report.sent.append(email.task_id or "(no task)")
    return mid


def _skip(s: Session, n: Notification | None, key: NoteKey, reason: str, sim, report: NotifyReport) -> None:
    """Record a skip once per (key, reason): no new rows or events on every loop."""
    now = utcnow_naive()
    if n is not None and n.state == SKIPPED and n.reason == reason:
        return
    if n is None:
        s.add(Notification(task_id=key.task_id, kind=key.kind, recipient=key.recipient, sequence=key.sequence,
                           state=SKIPPED, reason=reason, inbound_message_id=key.inbound_message_id,
                           created_utc=now, updated_utc=now))
    else:
        n.state, n.reason, n.updated_utc = SKIPPED, reason, now
    record_event(s, actor=AGENT, event_type="notification_skipped", sim_utc=sim, entity_type="notification",
                 entity_id=key.task_id, after={"recipient": key.recipient, "kind": key.kind, "state": SKIPPED},
                 reason=reason)
    log.warning("notification skipped", extra={"fields": {"event": "notification_skipped", "task_id": key.task_id,
                                                          "kind": key.kind, "reason": reason}})
    report.skipped.append((key.label, reason))


def _dry_run(s: Session, n: Notification | None, key: NoteKey, provider: MailProvider, email: OutboundEmail, sim,
             report: NotifyReport) -> None:
    """Store what WOULD be sent, once per notification key. Task status is not changed."""
    now = utcnow_naive()
    copy = _message_copy(email, provider, new_message_id(provider.name), sim, dry_run=True)
    s.add(copy)
    if n is None:
        s.add(Notification(task_id=key.task_id, kind=key.kind, recipient=key.recipient, sequence=key.sequence,
                           state=DRY_RUN, reason="DRY_RUN is on", provider=provider.name,
                           message_id=copy.message_id, inbound_message_id=key.inbound_message_id,
                           created_utc=now, updated_utc=now))
    else:
        n.state, n.reason, n.message_id, n.updated_utc = DRY_RUN, "DRY_RUN is on", copy.message_id, now
    record_event(s, actor=AGENT, event_type="notification_dry_run", sim_utc=sim, entity_type="notification",
                 entity_id=key.task_id, after={"recipient": key.recipient, "kind": key.kind, "state": DRY_RUN},
                 reason="DRY_RUN is on")
    log.info("notification dry run", extra={"fields": {"event": "notification_dry_run", "task_id": key.task_id,
                                                       "kind": key.kind}})
    report.dry_run.append(key.label)


def _message_copy(email: OutboundEmail, provider: MailProvider, mid: str, sim, *, dry_run: bool) -> Message:
    return Message(direction="out", provider=provider.name, message_id=mid, in_reply_to=email.in_reply_to,
                   from_addr=AGENT_ADDRESS, to_addr=email.to, subject=email.subject, body=email.body,
                   task_id=email.task_id, auto_submitted=True, dry_run=dry_run, real_utc=utcnow_naive(), sim_utc=sim)




def _sent_last_hour(s: Session, provider: MailProvider) -> int:
    """Real outbound in the last REAL hour: this provider's emails plus real chat posts (FR-14).

    One MAX_OUTBOUND_PER_HOUR budget for everything that reaches real people. Reserved
    (in-flight) rows count too: a step or digest for several recipients reserves them all
    before the first is delivered, and each must use up the budget.
    """
    since = utcnow_naive() - timedelta(hours=1)
    mails = s.scalar(select(func.count()).select_from(Notification).where(
        Notification.provider == provider.name, Notification.state.in_((SENT, RESERVED)),
        Notification.updated_utc >= since)) or 0
    return mails + real_chats_last_hour(s, since)


def real_chats_last_hour(s: Session, since) -> int:  # noqa: ANN001 - naive UTC datetime
    return s.scalar(select(func.count()).select_from(ChatPost).where(
        ChatPost.provider != "mock", ChatPost.state.in_((SENT, RESERVED)), ChatPost.updated_utc >= since)) or 0


def real_mails_last_hour(s: Session, since) -> int:  # noqa: ANN001 - naive UTC datetime
    return s.scalar(select(func.count()).select_from(Notification).where(
        Notification.provider != "mock", Notification.state.in_((SENT, RESERVED)),
        Notification.updated_utc >= since)) or 0
