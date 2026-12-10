"""FR-05 reminders, FR-04 backup activation and the FR-11 hierarchical escalation for
overdue tasks: the follow-up ladder. Deterministic; the LLM is never involved.

Ladder for one episode (times are SIMULATED, so time travel drives it):

    reminder 1       max(planned_end, notified_at, episode start) + NO_RESPONSE_MINUTES -> primary
    reminder k       previous step + REMINDER_INTERVAL_MIN  (k <= MAX_REMINDERS)
    backup           previous step + REMINDER_INTERVAL_MIN        -> backup assignee
    workstream_lead  previous step + ESCALATION_STEP_MIN          -> People 'Workstream Lead' of the task's stream
    manager          previous step + ESCALATION_STEP_MIN          -> CUTOVER_MANAGER_EMAIL + People 'Cutover Manager'
    leadership       previous step + ESCALATION_STEP_MIN          -> People 'Leadership'
    then nothing more in this episode (task status is never changed here)

planned_end is the plan's planned end or, for an undated plan, the end derived from
CUTOVER_START + durations (engine.forecast): with no such anchor the task is not overdue
and gets no follow-ups (never guessed).

WHY a step with nobody to contact is still recorded (outcome no_backup / no_contact):
the audit trail and the dashboard show the gap in the hierarchy, and the next step
becomes due at once instead of waiting.

WHY anchor each step on when the previous one actually FIRED (not on a fixed
timetable): after a pause or a "+1 day" jump the agent sends the next step only,
then waits a full interval again. People get spaced reminders, never a burst.

WHY an escalation step can follow at once: if the previous escalation step could
not reach anyone (no person for the role, not allow-listed, send failed), waiting
another ESCALATION_STEP_MIN would only lose time.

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

from cutover.adapters.mail_base import MailProvider, OutboundEmail
from cutover.clock import Clock
from cutover.config import Settings
from cutover.db import (
    Event,
    Followup,
    Interpretation,
    Person,
    Task,
    current_cycle_id,
    cycle_event_floor,
    is_paused,
    record_event,
    to_naive_utc,
    utcnow_naive,
)
from cutover.engine.access import Role
from cutover.engine.forecast import baseline_ends
from cutover.engine.summary import auto_summary_ids
from cutover.engine.notifier import NoteKey, NotifyReport, deliver, find_notification, prepare_notification
from cutover.engine.status import IN_PROGRESS, READY_NOTIFIED, canonical

log = logging.getLogger("cutover.followups")
AGENT = "agent"

REMINDER, BACKUP, MANAGER = "reminder", "backup", "manager"
WORKSTREAM_LEAD, LEADERSHIP = "workstream_lead", "leadership"
KIND_BY_STEP = {REMINDER: "reminder", BACKUP: "backup_escalation", WORKSTREAM_LEAD: "workstream_lead_escalation",
                MANAGER: "manager_escalation", LEADERSHIP: "leadership_escalation"}
FOLLOWUP_KINDS = frozenset(KIND_BY_STEP.values())
ELIGIBLE = {READY_NOTIFIED, IN_PROGRESS}
NOT_DELIVERED = {"skipped", "failed", "no_backup", "no_contact"}
ESCALATION_STEPS = (BACKUP, WORKSTREAM_LEAD, MANAGER, LEADERSHIP)
STEP_LABELS = {REMINDER: "Reminder", BACKUP: "Backup", WORKSTREAM_LEAD: "Workstream Lead",
               MANAGER: "Cutover Manager", LEADERSHIP: "Leadership"}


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
    stream: str | None = None
    # FR-11 escalation contacts (from the People sheet; lowercased)
    lead_emails: tuple[str, ...] = ()
    manager_emails: tuple[str, ...] = ()  # in addition to CUTOVER_MANAGER_EMAIL
    leadership_emails: tuple[str, ...] = ()
    planned_end_derived: bool = False  # planned_end came from CUTOVER_START + durations
    auto_summary: bool = False  # Phase 12: completes from its children; never followed up


@dataclass(frozen=True)
class PlannedStep:
    step: str
    number: int
    due_at: datetime
    recipients: tuple[str, ...]  # empty = nobody to contact for this role (no_backup / no_contact)
    reason: str

    @property
    def recipient(self) -> str | None:
        """Display / storage form: ", "-joined, or None when nobody can be contacted."""
        return ", ".join(self.recipients) or None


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
    if f.auto_summary:
        return "Auto summary task (completes from its children)"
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
    return [(REMINDER, k) for k in range(1, settings.max_reminders + 1)] + [
        (BACKUP, 1), (WORKSTREAM_LEAD, 1), (MANAGER, 1), (LEADERSHIP, 1)]


def _usable_backup(f: FollowupFacts) -> str | None:
    backup = _lower(f.backup_email)
    return backup if backup and backup != _lower(f.primary_email) else None


def _unique(emails: list[str | None]) -> tuple[str, ...]:
    out: list[str] = []
    for e in emails:
        e = _lower(e)
        if e and e not in out:
            out.append(e)
    return tuple(out)


def _recipients(f: FollowupFacts, step: str, settings: Settings) -> tuple[str, ...]:
    if step == REMINDER:
        return _unique([f.primary_email])
    if step == BACKUP:
        return _unique([_usable_backup(f)])
    if step == WORKSTREAM_LEAD:
        return _unique(list(f.lead_emails))
    if step == MANAGER:
        return _unique([settings.cutover_manager_email, *f.manager_emails])
    return _unique(list(f.leadership_emails))


def _base_due(f: FollowupFacts, step: str, prev: DoneStep | None, settings: Settings) -> datetime:
    """Due time of `step` given the previous fired step (ignores the reply delay)."""
    if prev is None:  # a new episode counts from the override, not from the old planned end
        anchors = [f.planned_end, f.notified_at] + ([f.episode_started_at] if f.episode_started_at else [])
        return max(anchors) + timedelta(minutes=settings.no_response_minutes)
    if step in ESCALATION_STEPS and step != BACKUP:
        if prev.step in ESCALATION_STEPS and prev.outcome in NOT_DELIVERED:
            return prev.fired_at  # nobody reached at the previous level: go up now
        return prev.fired_at + timedelta(minutes=settings.escalation_step_min)
    return prev.fired_at + timedelta(minutes=settings.reminder_interval_min)


def _with_reply_delay(due: datetime, f: FollowupFacts, settings: Settings) -> datetime:
    if f.last_reply_at is None:
        return due
    return max(due, f.last_reply_at + timedelta(minutes=settings.reminder_interval_min))


def _reason(f: FollowupFacts, step: str, number: int, recipients: tuple[str, ...], settings: Settings) -> str:
    if step == REMINDER:
        return f"overdue: reminder {number} of {settings.max_reminders}"
    if step == BACKUP:
        return ("overdue after reminders: backup asked to take over" if recipients
                else "overdue after reminders: no backup assignee in the plan")
    if step == WORKSTREAM_LEAD:
        return ("overdue after backup step: escalated to the Workstream Lead" if recipients
                else f"no Workstream Lead for stream '{f.stream or '-'}' in the People sheet")
    if step == MANAGER:
        return ("overdue after Workstream Lead step: escalated to the Cutover Manager" if recipients
                else "no Cutover Manager: set CUTOVER_MANAGER_EMAIL or add a 'Cutover Manager' to People")
    return ("overdue after Cutover Manager step: escalated to Leadership (FR-11)" if recipients
            else "no 'Leadership' person in the People sheet")


def empty_outcome(step: str) -> str:
    """Outcome recorded when a step has nobody to contact."""
    return "no_backup" if step == BACKUP else "no_contact"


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
    recipients = _recipients(f, step, settings)
    return PlannedStep(step, number, due, recipients, _reason(f, step, number, recipients, settings))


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
    def assumed(step: str, recipients: tuple[str, ...]) -> str:  # delivered if there is anyone to contact
        return "sent" if recipients else empty_outcome(step)

    prev = DoneStep(nxt.step, nxt.number, nxt.due_at, assumed(nxt.step, nxt.recipients))
    for step, number in seq[seq.index((nxt.step, nxt.number)) + 1:]:
        when = _base_due(f, step, prev, settings)
        items.append(LadderItem(step, number, when, "later"))
        prev = DoneStep(step, number, when, assumed(step, _recipients(f, step, settings)))
    return items


# --- DB part ---------------------------------------------------------------------------------


def _aware(dt: datetime | None, tz: tzinfo) -> datetime | None:
    return dt.replace(tzinfo=UTC).astimezone(tz) if dt is not None else None


def load_contacts(s: Session) -> tuple[dict[str, tuple[str, ...]], tuple[str, ...], tuple[str, ...]]:
    """People-sheet escalation contacts: (leads by casefolded stream, cutover managers, leadership)."""
    leads: dict[str, list[str]] = {}
    managers: list[str] = []
    leadership: list[str] = []
    for p in s.scalars(select(Person).where(Person.role.is_not(None)).order_by(Person.email)):
        if p.role == Role.WORKSTREAM_LEAD and p.stream:
            leads.setdefault(p.stream.strip().casefold(), []).append(p.email)
        elif p.role == Role.CUTOVER_MANAGER:
            managers.append(p.email)
        elif p.role == Role.LEADERSHIP:
            leadership.append(p.email)
    return {k: tuple(v) for k, v in leads.items()}, tuple(managers), tuple(leadership)


def _derived_ends(s: Session, tz: tzinfo, settings: Settings | None) -> dict[str, datetime]:
    """Planned ends derived from the effective cutover start (empty when it is not set)."""
    from cutover.engine.cutover_start import effective_cutover_start
    from cutover.engine.task_repo import load_forecast_inputs  # local: task_repo imports engine modules

    start = effective_cutover_start(s, settings)[0] if settings is not None else None
    if start is None:
        return {}
    return baseline_ends(load_forecast_inputs(s, tz, settings), start)


def load_facts(s: Session, tz: tzinfo, task_ids: list[str] | None = None,
               settings: Settings | None = None) -> dict[str, FollowupFacts]:
    """FollowupFacts for every non-removed task (or the given ones).

    With settings, a task without a planned end uses the end derived from CUTOVER_START.
    Only the current test cycle's steps, replies and overrides count.
    """
    q = select(Task).where(Task.removed.is_(False))
    if task_ids is not None:
        q = q.where(Task.task_id.in_(task_ids))
    tasks = list(s.scalars(q.order_by(Task.sheet_row, Task.task_id)))
    ids = [t.task_id for t in tasks]

    cycle = current_cycle_id(s)
    steps: dict[str, list[Followup]] = {}
    for row in s.scalars(select(Followup).where(Followup.cycle_id == cycle, Followup.task_id.in_(ids))):
        steps.setdefault(row.task_id, []).append(row)
    replies: dict[tuple[str, str], datetime] = {
        (tid, sender): last for tid, sender, last in s.execute(
            select(Interpretation.task_id, Interpretation.sender, func.max(Interpretation.sim_utc))
            .where(Interpretation.cycle_id == cycle, Interpretation.task_id.in_(ids))
            .group_by(Interpretation.task_id, Interpretation.sender))}

    floor = cycle_event_floor(s)  # overrides from an old cycle must not start this cycle's episode
    overrides: dict[str, datetime] = dict(s.execute(
        select(Event.entity_id, func.max(Event.sim_utc))
        .where(Event.event_type == "task_status_override", Event.entity_id.in_(ids),
               *([Event.id >= floor] if floor is not None else []))
        .group_by(Event.entity_id)).all())

    leads, managers, leadership = load_contacts(s)
    derived = _derived_ends(s, tz, settings)
    autos = auto_summary_ids(s)
    out: dict[str, FollowupFacts] = {}
    for t in tasks:
        planned_end = _aware(t.planned_end_utc, tz)
        is_derived = planned_end is None and t.task_id in derived
        if is_derived:
            planned_end = derived[t.task_id]
        assignees = {_lower(t.primary_email), _lower(t.backup_email)} - {""}
        reply_times = [v for (tid, sender), v in replies.items() if tid == t.task_id and _lower(sender) in assignees]
        done = tuple(DoneStep(r.step, r.number, _aware(r.fired_sim_utc, tz), r.outcome)
                     for r in steps.get(t.task_id, []) if r.episode == t.followup_episode)
        out[t.task_id] = FollowupFacts(
            task_id=t.task_id, name=t.name, status=t.status, planned_end=planned_end,
            notified_at=_aware(t.ready_notified_sim_utc, tz), primary_email=t.primary_email,
            backup_email=t.backup_email, removed=t.removed, quarantined=t.quarantined,
            last_reply_at=_aware(max(reply_times), tz) if reply_times else None,
            episode=t.followup_episode or 0,
            episode_started_at=_aware(overrides.get(t.task_id), tz) if t.followup_episode else None, done=done,
            stream=t.stream, lead_emails=leads.get((t.stream or "").strip().casefold(), ()),
            manager_emails=managers, leadership_emails=leadership, planned_end_derived=is_derived,
            auto_summary=t.task_id in autos)
    return out


@dataclass
class FollowupReport:
    paused: bool = False
    fired: list[tuple[str, str, int, str]] = field(default_factory=list)  # (task, step, number, outcome)
    notify: NotifyReport = field(default_factory=NotifyReport)

    def anything_new(self) -> bool:
        return bool(self.fired)


def process_followups(engine: Engine, mailer: MailProvider, settings: Settings, clock: Clock) -> FollowupReport:
    """One pass: fire every due step (at most one per task, plus the next escalation
    level at once when a level reached nobody). Safe to call every loop."""
    report = FollowupReport()
    now = clock.now()
    with Session(engine) as s:
        if is_paused(s):
            report.paused = True
            return report
        candidates = [f for f in load_facts(s, now.tzinfo, settings=settings).values()
                      if ineligible_reason(f) is None]

    for facts in candidates:
        for _ in range(len(ESCALATION_STEPS) + 1):
            step = next_step(facts, now, settings)
            if step is None:
                break
            outcome = _fire(engine, mailer, settings, clock, facts, step, report)
            if report.paused or report.notify.paused or report.notify.auto_paused:
                return report
            if outcome is None or not (step.step in ESCALATION_STEPS and outcome in NOT_DELIVERED):
                break
            with Session(engine) as s:  # this level reached nobody: the next level is due now
                facts = load_facts(s, now.tzinfo, [facts.task_id], settings=settings)[facts.task_id]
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
            to_send: list[tuple[int, OutboundEmail]] = []
            states: list[str] = []
            if not step.recipients:
                f.outcome = empty_outcome(step.step)
            for rcpt in step.recipients:  # one notification per recipient: (task, kind, recipient, followup id)
                key = NoteKey(task_id=task.task_id, kind=KIND_BY_STEP[step.step], recipient=rcpt, sequence=f.id)
                email = followup_emails.render(s, f, settings, recipient=rcpt)
                n_id = prepare_notification(s, mailer, settings, clock, key, lambda e=email: e, sim, report.notify)
                if n_id is None:  # skipped / dry run: prepare recorded the notification row
                    n = find_notification(s, key)
                    states.append(n.state if n is not None else "skipped")
                    f.notification_id = f.notification_id or (n.id if n is not None else None)
                else:
                    to_send.append((n_id, email))
                    f.notification_id = f.notification_id or n_id
                if report.notify.auto_paused:
                    break
            if step.recipients and not to_send:
                f.outcome = _combined(states)
            record_event(s, actor=AGENT, event_type="followup_fired", sim_utc=sim, entity_type="task",
                         entity_id=task.task_id,
                         after={"step": step.step, "number": step.number, "episode": facts.episode,
                                "recipient": step.recipient, "due": step.due_at, "followup_id": f.id},
                         reason=step.reason)
            f_id, outcome = f.id, f.outcome
    except IntegrityError:
        log.info("followup raced", extra={"fields": {"event": "followup_race", "task_id": facts.task_id}})
        return None

    if to_send:
        sent = [deliver(engine, mailer, clock, n_id, email, actor=AGENT, report=report.notify,
                        settings=settings) is not None for n_id, email in to_send]
        outcome = "sent" if any(sent) else _combined(states + ["failed"])
        with Session(engine) as s, s.begin():
            s.get(Followup, f_id).outcome = outcome

    report.fired.append((facts.task_id, step.step, step.number, outcome))
    log.info("followup fired", extra={"fields": {"event": "followup_fired", "task_id": facts.task_id,
                                                 "step": step.step, "number": step.number, "outcome": outcome}})
    return outcome


def _combined(states: list[str]) -> str:
    """One outcome for a step sent to several people: the best thing that happened."""
    for state in ("sent", "dry_run", "failed"):
        if state in states:
            return state
    return "skipped"


def run_now(engine: Engine, mailer: MailProvider, settings: Settings, clock: Clock, *, actor: str) -> FollowupReport:
    """Manual 'Run follow-ups now' (UI): same rules as the loop, plus an audit event."""
    report = process_followups(engine, mailer, settings, clock)
    with Session(engine) as s, s.begin():
        record_event(s, actor=actor, event_type="followups_run_manual", sim_utc=to_naive_utc(clock.now()),
                     entity_type="control", entity_id="followups",
                     after={"paused": report.paused, "fired": report.fired}, reason="manual run")
    return report
