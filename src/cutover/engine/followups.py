"""FR-05 reminders, FR-04 backup activation and Cutover Manager escalation for
overdue tasks: the follow-up ladder. Deterministic; the LLM is never involved.

Ladder for one episode (times are SIMULATED, so time travel drives it):

    reminder 1   max(planned_end, notified_at, episode start) + NO_RESPONSE_MINUTES -> primary
    reminder k   previous step + REMINDER_INTERVAL_MIN  (k <= MAX_REMINDERS)
    backup       previous step + REMINDER_INTERVAL_MIN                 -> backup
    manager      backup step  + ESCALATION_STEP_MIN                    -> Cutover Manager
    then nothing more in this episode (task status is never changed here)

WHY anchor each step on when the previous one actually FIRED (not on a fixed
timetable): after a pause or a "+1 day" jump the agent sends the next step only,
then waits a full interval again. People get spaced reminders, never a burst.

WHY the manager step can follow at once: if the backup step could not reach
anyone (no backup in the plan, not allow-listed, send failed), waiting another
ESCALATION_STEP_MIN would only lose time.

An assignee reply (e.g. "working on it") pushes the next step to at least
reply + REMINDER_INTERVAL_MIN. A Cutover Manager status override starts a new
episode (tasks.followup_episode), i.e. a fresh ladder.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, tzinfo

from sqlalchemy import Engine, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from cutover.adapters.mail_base import MailProvider
from cutover.clock import Clock
from cutover.config import Settings
from cutover.db import (
    Event,
    Followup,
    Interpretation,
    Task,
    is_paused,
    record_event,
    to_naive_utc,
    utcnow_naive,
)
from cutover.engine.notifier import NoteKey, NotifyReport, deliver, find_notification, prepare_notification
from cutover.engine.status import IN_PROGRESS, READY_NOTIFIED, canonical

log = logging.getLogger("cutover.followups")
AGENT = "agent"

REMINDER, BACKUP, MANAGER = "reminder", "backup", "manager"
KIND_BY_STEP = {REMINDER: "reminder", BACKUP: "backup_escalation", MANAGER: "manager_escalation"}
FOLLOWUP_KINDS = frozenset(KIND_BY_STEP.values())
ELIGIBLE = {READY_NOTIFIED, IN_PROGRESS}
NOT_DELIVERED = {"skipped", "failed", "no_backup"}


# --- pure part ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DoneStep:
    step: str
    number: int
    fired_at: datetime  # aware
    outcome: str


@dataclass(frozen=True)
class FollowupFacts:
    """What the ladder needs about one task, for its CURRENT episode only."""

    task_id: str
    status: str
    planned_end: datetime | None  # aware
    notified_at: datetime | None  # aware; when the agent sent the ready email
    primary_email: str | None
    backup_email: str | None
    removed: bool = False
    quarantined: bool = False
    last_reply_at: datetime | None = None  # last processed reply from primary/backup
    episode: int = 0
    episode_started_at: datetime | None = None  # last Cutover Manager override (aware)
    done: tuple[DoneStep, ...] = ()
    name: str = ""


@dataclass(frozen=True)
class PlannedStep:
    step: str
    number: int
    due_at: datetime
    recipient: str | None  # None = backup step without a usable backup; "" = manager address not set
    reason: str


@dataclass(frozen=True)
class LadderItem:
    step: str
    number: int
    when: datetime  # fired time (done) or due/projected time
    state: str  # done | next | later
    outcome: str | None = None


def _lower(value: str | None) -> str:
    return (value or "").strip().lower()


def ineligible_reason(f: FollowupFacts) -> str | None:
    """Why this task gets no follow-ups right now (None = eligible)."""
    if f.removed:
        return "removed from the plan"
    if f.quarantined:
        return "quarantined"
    status = canonical(f.status)
    if status not in ELIGIBLE:
        return f"status is '{f.status}'"
    if f.planned_end is None:
        return "no planned end"
    if f.notified_at is None:
        return "not notified by the agent"
    return None


def _sequence(settings: Settings) -> list[tuple[str, int]]:
    return [(REMINDER, k) for k in range(1, settings.max_reminders + 1)] + [(BACKUP, 1), (MANAGER, 1)]


def _usable_backup(f: FollowupFacts) -> str | None:
    backup = _lower(f.backup_email)
    return backup if backup and backup != _lower(f.primary_email) else None


def _recipient(f: FollowupFacts, step: str, settings: Settings) -> str | None:
    if step == REMINDER:
        return _lower(f.primary_email)
    if step == BACKUP:
        return _usable_backup(f)
    return _lower(settings.cutover_manager_email)


def _base_due(f: FollowupFacts, step: str, prev: DoneStep | None, settings: Settings) -> datetime:
    """Due time of `step` given the previous fired step (ignores the reply delay)."""
    if prev is None:  # a new episode counts from the override, not from the old planned end
        anchors = [f.planned_end, f.notified_at] + ([f.episode_started_at] if f.episode_started_at else [])
        return max(anchors) + timedelta(minutes=settings.no_response_minutes)
    if step == MANAGER and prev.step == BACKUP and prev.outcome in NOT_DELIVERED:
        return prev.fired_at  # nobody reached at the backup step: escalate now
    gap = settings.escalation_step_min if step == MANAGER else settings.reminder_interval_min
    return prev.fired_at + timedelta(minutes=gap)


def _with_reply_delay(due: datetime, f: FollowupFacts, settings: Settings) -> datetime:
    if f.last_reply_at is None:
        return due
    return max(due, f.last_reply_at + timedelta(minutes=settings.reminder_interval_min))


def _reason(step: str, number: int, recipient: str | None, settings: Settings) -> str:
    if step == REMINDER:
        return f"overdue: reminder {number} of {settings.max_reminders}"
    if step == BACKUP:
        return ("overdue after reminders: backup asked to take over" if recipient
                else "overdue after reminders: no backup assignee in the plan")
    return "overdue after reminders and backup step: escalated to the Cutover Manager"


def upcoming(f: FollowupFacts, settings: Settings) -> PlannedStep | None:
    """The next step of the ladder and its due time (whether or not it is due yet)."""
    if ineligible_reason(f) is not None:
        return None
    done = {(d.step, d.number) for d in f.done}
    pending = [s for s in _sequence(settings) if s not in done]
    if not pending:
        return None  # ladder finished for this episode
    step, number = pending[0]
    prev = max(f.done, key=lambda d: d.fired_at) if f.done else None
    due = _with_reply_delay(_base_due(f, step, prev, settings), f, settings)
    recipient = _recipient(f, step, settings)
    return PlannedStep(step, number, due, recipient, _reason(step, number, recipient, settings))


def next_step(f: FollowupFacts, now: datetime, settings: Settings) -> PlannedStep | None:
    """The step to fire at `now`, or None. At most one step per call."""
    step = upcoming(f, settings)
    return step if step is not None and step.due_at <= now else None


def projected_ladder(f: FollowupFacts, settings: Settings) -> list[LadderItem]:
    """Done steps with their fired times, then the remaining steps if each fires on time."""
    if ineligible_reason(f) is not None:
        return []
    items = [LadderItem(d.step, d.number, d.fired_at, "done", d.outcome)
             for d in sorted(f.done, key=lambda d: d.fired_at)]
    nxt = upcoming(f, settings)
    if nxt is None:
        return items
    items.append(LadderItem(nxt.step, nxt.number, nxt.due_at, "next"))
    seq = _sequence(settings)
    prev = DoneStep(nxt.step, nxt.number, nxt.due_at, "sent")  # assume it gets delivered
    for step, number in seq[seq.index((nxt.step, nxt.number)) + 1:]:
        when = _base_due(f, step, prev, settings)
        items.append(LadderItem(step, number, when, "later"))
        prev = DoneStep(step, number, when, "sent")
    return items


# --- DB part ---------------------------------------------------------------------------------


def _aware(dt: datetime | None, tz: tzinfo) -> datetime | None:
    return dt.replace(tzinfo=UTC).astimezone(tz) if dt is not None else None


def load_facts(s: Session, tz: tzinfo, task_ids: list[str] | None = None) -> dict[str, FollowupFacts]:
    """FollowupFacts for every non-removed task (or the given ones)."""
    q = select(Task).where(Task.removed.is_(False))
    if task_ids is not None:
        q = q.where(Task.task_id.in_(task_ids))
    tasks = list(s.scalars(q.order_by(Task.sheet_row, Task.task_id)))
    ids = [t.task_id for t in tasks]

    steps: dict[str, list[Followup]] = {}
    for row in s.scalars(select(Followup).where(Followup.task_id.in_(ids))):
        steps.setdefault(row.task_id, []).append(row)
    replies: dict[tuple[str, str], datetime] = {
        (tid, sender): last for tid, sender, last in s.execute(
            select(Interpretation.task_id, Interpretation.sender, func.max(Interpretation.sim_utc))
            .where(Interpretation.task_id.in_(ids)).group_by(Interpretation.task_id, Interpretation.sender))}

    overrides: dict[str, datetime] = dict(s.execute(
        select(Event.entity_id, func.max(Event.sim_utc))
        .where(Event.event_type == "task_status_override", Event.entity_id.in_(ids)).group_by(Event.entity_id)).all())

    out: dict[str, FollowupFacts] = {}
    for t in tasks:
        assignees = {_lower(t.primary_email), _lower(t.backup_email)} - {""}
        reply_times = [v for (tid, sender), v in replies.items() if tid == t.task_id and _lower(sender) in assignees]
        done = tuple(DoneStep(r.step, r.number, _aware(r.fired_sim_utc, tz), r.outcome)
                     for r in steps.get(t.task_id, []) if r.episode == t.followup_episode)
        out[t.task_id] = FollowupFacts(
            task_id=t.task_id, name=t.name, status=t.status, planned_end=_aware(t.planned_end_utc, tz),
            notified_at=_aware(t.ready_notified_sim_utc, tz), primary_email=t.primary_email,
            backup_email=t.backup_email, removed=t.removed, quarantined=t.quarantined,
            last_reply_at=_aware(max(reply_times), tz) if reply_times else None,
            episode=t.followup_episode or 0,
            episode_started_at=_aware(overrides.get(t.task_id), tz) if t.followup_episode else None, done=done)
    return out


@dataclass
class FollowupReport:
    paused: bool = False
    fired: list[tuple[str, str, int, str]] = field(default_factory=list)  # (task, step, number, outcome)
    notify: NotifyReport = field(default_factory=NotifyReport)

    def anything_new(self) -> bool:
        return bool(self.fired)


def process_followups(engine: Engine, mailer: MailProvider, settings: Settings, clock: Clock) -> FollowupReport:
    """One pass: fire every due step (at most one per task, plus an immediate manager
    step after an undelivered backup step). Safe to call every loop."""
    report = FollowupReport()
    now = clock.now()
    with Session(engine) as s:
        if is_paused(s):
            report.paused = True
            return report
        candidates = [f for f in load_facts(s, now.tzinfo).values() if ineligible_reason(f) is None]

    for facts in candidates:
        for _ in range(2):
            step = next_step(facts, now, settings)
            if step is None:
                break
            outcome = _fire(engine, mailer, settings, clock, facts, step, report)
            if report.paused or report.notify.paused or report.notify.auto_paused:
                return report
            if outcome is None or not (step.step == BACKUP and outcome in NOT_DELIVERED):
                break
            with Session(engine) as s:  # backup reached nobody: the manager step is due now
                facts = load_facts(s, now.tzinfo, [facts.task_id])[facts.task_id]
    return report


def _fire(engine: Engine, mailer: MailProvider, settings: Settings, clock: Clock, facts: FollowupFacts,
          step: PlannedStep, report: FollowupReport) -> str | None:
    """Record the step (idempotency key), reserve and deliver its email. Returns the outcome."""
    from cutover.engine import followup_emails  # local: followup_emails imports this module

    sim = to_naive_utc(clock.now())
    try:
        with Session(engine) as s, s.begin():
            if is_paused(s):
                report.paused = True
                return None
            task = s.get(Task, facts.task_id)
            # Re-check inside the transaction: a reply or an override may have just changed the task.
            if task is None or canonical(task.status) not in ELIGIBLE or task.followup_episode != facts.episode:
                return None
            f = Followup(task_id=task.task_id, episode=facts.episode, step=step.step, number=step.number,
                         due_sim_utc=to_naive_utc(step.due_at), fired_sim_utc=sim, recipient=step.recipient,
                         outcome="reserved", reason=step.reason, real_utc=utcnow_naive())
            s.add(f)
            s.flush()  # unique (task, episode, step, number): IntegrityError if another process fired it
            n_id = email = None
            if step.recipient is None:
                f.outcome = "no_backup"
            else:
                key = NoteKey(task_id=task.task_id, kind=KIND_BY_STEP[step.step], recipient=step.recipient,
                              sequence=f.id)
                email = followup_emails.render(s, f, settings)
                n_id = prepare_notification(s, mailer, settings, clock, key, lambda e=email: e, sim, report.notify)
                if n_id is None:  # skipped / dry run: prepare recorded the notification row
                    n = find_notification(s, key)
                    f.outcome = n.state if n is not None else "skipped"
                    f.notification_id = n.id if n is not None else None
                else:
                    f.notification_id = n_id
            record_event(s, actor=AGENT, event_type="followup_fired", sim_utc=sim, entity_type="task",
                         entity_id=task.task_id,
                         after={"step": step.step, "number": step.number, "episode": facts.episode,
                                "recipient": step.recipient, "due": step.due_at, "followup_id": f.id},
                         reason=step.reason)
            f_id, outcome = f.id, f.outcome
    except IntegrityError:
        log.info("followup raced", extra={"fields": {"event": "followup_race", "task_id": facts.task_id}})
        return None

    if n_id is not None:
        mid = deliver(engine, mailer, clock, n_id, email, actor=AGENT, report=report.notify)
        outcome = "sent" if mid is not None else "failed"
        with Session(engine) as s, s.begin():
            s.get(Followup, f_id).outcome = outcome

    report.fired.append((facts.task_id, step.step, step.number, outcome))
    log.info("followup fired", extra={"fields": {"event": "followup_fired", "task_id": facts.task_id,
                                                 "step": step.step, "number": step.number, "outcome": outcome}})
    return outcome


def run_now(engine: Engine, mailer: MailProvider, settings: Settings, clock: Clock, *, actor: str) -> FollowupReport:
    """Manual 'Run follow-ups now' (UI): same rules as the loop, plus an audit event."""
    report = process_followups(engine, mailer, settings, clock)
    with Session(engine) as s, s.begin():
        record_event(s, actor=actor, event_type="followups_run_manual", sim_utc=to_naive_utc(clock.now()),
                     entity_type="control", entity_id="followups",
                     after={"paused": report.paused, "fired": report.fired}, reason="manual run")
    return report
