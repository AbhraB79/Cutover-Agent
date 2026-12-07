"""FR-14 overdue group chat: when a task is more than TEAMS_CHAT_OVERDUE_MIN past its
planned end, open ONE group chat per task and follow-up episode with the people who
can fix it, and post one fixed-template message. Code decides; no LLM involved.

Who is in the chat (FR-14): the primary and backup assignee, the Cutover Manager(s)
(CUTOVER_MANAGER_EMAIL + People role 'Cutover Manager') and the People manager_email
of the primary and of the backup. Members not in ALLOWLIST_EMAILS are left out (and
listed in the audit trail); with nobody left the chat is 'skipped', never created.

Which tasks: Ready - Notified, In Progress or Blocked, not removed / quarantined, with
a planned end from the plan or derived from CUTOVER_START (engine.forecast). No planned
end -> no chat (never guessed). On Hold - Manager is already with the Cutover Manager.

Idempotency (golden rule 5): chat_posts has a unique (task_id, episode, kind) row,
reserved and committed BEFORE the provider is called. A restart finds the row and
never creates the chat again; a Cutover Manager status override starts a new episode
(tasks.followup_episode), which allows exactly one new chat.

Safety: the global pause stops everything. A real provider (Graph, later) also needs
DRY_RUN off, a zero simulated-clock offset and room under MAX_OUTBOUND_PER_HOUR
(shared with email), checked per member by engine.outbound_guard.OutboundGuard.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from string import Template

from sqlalchemy import Engine, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from cutover.adapters.chat_base import ChatMember, ChatProvider, OutboundChat
from cutover.adapters.mail_base import task_tag
from cutover.clock import Clock
from cutover.config import Settings
from cutover.db import (
    ChatPost,
    Followup,
    Person,
    Task,
    current_cycle_id,
    is_paused,
    record_event,
    to_naive_utc,
    utcnow_naive,
)
from cutover.engine import followups
from cutover.engine.followup_emails import duration_text, forecast_text, local_time
from cutover.redact import safe_error
from cutover.engine.outbound_guard import OutboundGuard, Verdict, is_allowlisted
from cutover.engine.status import BLOCKED, IN_PROGRESS, READY_NOTIFIED, canonical
from cutover.engine.task_repo import compute_forecast

log = logging.getLogger("cutover.overdue_chat")
AGENT = "agent"
KIND = "overdue_chat"
CHAT_ELIGIBLE = {READY_NOTIFIED, IN_PROGRESS, BLOCKED}
RESERVED, SENT, FAILED, SKIPPED, DRY_RUN = "reserved", "sent", "failed", "skipped", "dry_run"
FINAL_STATES = {RESERVED, SENT, FAILED}  # never retried automatically; skipped / dry_run may upgrade
TEMPLATE = Path(__file__).resolve().parents[1] / "templates" / "overdue_chat.txt"


# --- pure part ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ChatFacts:
    """What the FR-14 rule needs about one task, for its current follow-up episode."""

    task_id: str
    status: str
    planned_end: datetime | None  # aware; from the plan or derived from CUTOVER_START
    primary_email: str | None = None
    backup_email: str | None = None
    primary_manager: str | None = None  # People manager_email of the primary
    backup_manager: str | None = None
    manager_emails: tuple[str, ...] = ()  # People role 'Cutover Manager'
    episode: int = 0
    removed: bool = False
    quarantined: bool = False
    name: str = ""
    auto_summary: bool = False  # Phase 12: never gets an overdue chat


def ineligible_reason(f: ChatFacts) -> str | None:
    if f.removed:
        return "removed from the plan"
    if f.auto_summary:
        return "Auto summary task (completes from its children)"
    if f.quarantined:
        return "quarantined"
    if canonical(f.status) not in CHAT_ELIGIBLE:
        return f"status is '{f.status}'"
    if f.planned_end is None:
        return "no planned end (and none derived from CUTOVER_START)"
    return None


def threshold_at(f: ChatFacts, settings: Settings) -> datetime | None:
    """The chat is due once now is MORE than this (FR-14: 'more than 30 mins overdue')."""
    if ineligible_reason(f) is not None:
        return None
    return f.planned_end + timedelta(minutes=settings.teams_chat_overdue_min)


def is_due(f: ChatFacts, now: datetime, settings: Settings) -> bool:
    at = threshold_at(f, settings)
    return at is not None and now > at


def members(f: ChatFacts, settings: Settings) -> tuple[str, ...]:
    """FR-14 member list, lowercased, duplicates removed, in a stable order."""
    out: list[str] = []
    for e in (f.primary_email, f.backup_email, settings.cutover_manager_email, *f.manager_emails,
              f.primary_manager, f.backup_manager):
        e = (e or "").strip().lower()
        if e and e not in out:
            out.append(e)
    return tuple(out)


# --- DB part ------------------------------------------------------------------------------


def load_chat_facts(s: Session, tz, settings: Settings,  # noqa: ANN001 - tzinfo
                    task_ids: list[str] | None = None) -> dict[str, ChatFacts]:
    """ChatFacts for every non-removed task, reusing the follow-up ladder's facts
    (same planned end incl. CUTOVER_START derivation, same episode, same People contacts)."""
    base = followups.load_facts(s, tz, task_ids, settings=settings)
    managers = {p.email: p.manager_email for p in s.scalars(select(Person))}

    def mgr(email: str | None) -> str | None:
        return managers.get((email or "").strip().lower())

    return {tid: ChatFacts(task_id=tid, name=f.name, status=f.status, planned_end=f.planned_end,
                           primary_email=f.primary_email, backup_email=f.backup_email,
                           primary_manager=mgr(f.primary_email), backup_manager=mgr(f.backup_email),
                           manager_emails=f.manager_emails, episode=f.episode, removed=f.removed,
                           quarantined=f.quarantined, auto_summary=f.auto_summary)
            for tid, f in base.items()}


@dataclass
class ChatReport:
    paused: bool = False
    auto_paused: bool = False
    posted: list[str] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)
    dry_run: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)

    def anything_new(self) -> bool:
        return bool(self.posted or self.skipped or self.dry_run or self.failed or self.auto_paused)


def render(s: Session, f: ChatFacts, settings: Settings, now: datetime) -> tuple[str, str]:
    """(topic, body) from templates/overdue_chat.txt. Plan text is data, never markup."""
    task = s.get(Task, f.task_id)
    fc = compute_forecast(s, now, settings)
    late = int((now - f.planned_end).total_seconds() // 60)
    derived = task.planned_end_utc is None
    steps = s.scalars(select(Followup).where(Followup.cycle_id == current_cycle_id(s), Followup.task_id == f.task_id,
                                             Followup.episode == f.episode)
                      .order_by(Followup.fired_sim_utc, Followup.id)).all()
    history = "\n".join(
        f"  - {local_time(r.fired_sim_utc, settings, False)}  "
        f"{('reminder ' + str(r.number)) if r.step == followups.REMINDER else followups.STEP_LABELS[r.step].lower()}"
        f": {r.outcome}" for r in steps) or "  (none yet)"
    body = Template(TEMPLATE.read_text(encoding="utf-8")).substitute(
        task_id=task.task_id, task_name=task.name, system=task.system or "-", phase=task.phase or "-",
        stream=task.stream or "-", status=task.status, primary=task.primary_email or "-",
        backup=task.backup_email or "(none)",
        planned_end=local_time(f.planned_end.astimezone(UTC).replace(tzinfo=None), settings)
        + (" (derived from CUTOVER_START)" if derived else ""),
        late=duration_text(late), threshold=str(settings.teams_chat_overdue_min), history=history,
        forecast=forecast_text(fc, task.task_id, settings), tag=task_tag(task.task_id))
    topic = f"{task_tag(task.task_id)} Overdue: {task.name}"
    return topic, body


def process_overdue_chats(engine: Engine, provider: ChatProvider, settings: Settings, clock: Clock) -> ChatReport:
    """One pass: open the FR-14 chat for every task that is due and has none this episode."""
    report = ChatReport()
    now = clock.now()
    with Session(engine) as s:
        if is_paused(s):
            report.paused = True
            return report
        done = {(r.task_id, r.episode): r.state for r in s.scalars(
            select(ChatPost).where(ChatPost.kind == KIND, ChatPost.cycle_id == current_cycle_id(s)))}
        due = [f for f in load_chat_facts(s, now.tzinfo, settings).values()
               if is_due(f, now, settings) and done.get((f.task_id, f.episode)) not in FINAL_STATES]
    for f in due:
        _post(engine, provider, settings, clock, f, report)
        if report.paused or report.auto_paused:
            break
    return report


def _post(engine: Engine, provider: ChatProvider, settings: Settings, clock: Clock, f: ChatFacts,
          report: ChatReport) -> None:
    now = clock.now()
    sim = to_naive_utc(now)
    try:
        with Session(engine) as s, s.begin():
            if is_paused(s):
                report.paused = True
                return
            task = s.get(Task, f.task_id)
            if task is None or canonical(task.status) not in CHAT_ELIGIBLE or (task.followup_episode or 0) != f.episode:
                return  # a reply or an override changed the task since we looked
            row = s.scalars(select(ChatPost).where(ChatPost.cycle_id == current_cycle_id(s),
                                                   ChatPost.task_id == f.task_id, ChatPost.episode == f.episode,
                                                   ChatPost.kind == KIND)).one_or_none()
            if row is not None and row.state in FINAL_STATES:
                return
            wanted = members(f, settings)
            excluded = {m: "not in ALLOWLIST_EMAILS" for m in wanted if not is_allowlisted(m, settings)}
            topic, body = render(s, f, settings, now)
            if provider.is_real and not excluded.keys() >= set(wanted):
                if settings.dry_run:
                    if row is not None and row.state == DRY_RUN:
                        return  # one stored copy per key; it upgrades once DRY_RUN is off
                    _record(s, row, f, provider, wanted, excluded, DRY_RUN, "DRY_RUN is on", topic, body, sim)
                    report.dry_run.append(f.task_id)
                    return
                guard = OutboundGuard(settings, clock)
                for m in [m for m in wanted if m not in excluded]:
                    d = guard.check_reserve(s, is_real=True, recipient=m)
                    if d.verdict == Verdict.TRIP:
                        guard.trip(s, d.reason, actor=AGENT, sim_utc=sim)
                        report.auto_paused = True
                        return
                    if not d.allowed:
                        excluded[m] = d.reason
            included = [m for m in wanted if m not in excluded]
            if not included:
                reason = "nobody in the chat is allowed: " + "; ".join(f"{m}: {r}" for m, r in excluded.items())
                if row is None or row.state != SKIPPED or row.reason != reason:
                    _record(s, row, f, provider, wanted, excluded, SKIPPED, reason, topic, body, sim)
                    report.skipped.append((f.task_id, reason))
                return
            row = _record(s, row, f, provider, included, excluded, RESERVED, None, topic, body, sim, event=False)
            row_id, cycle = row.id, row.cycle_id
    except IntegrityError:  # another process reserved the same key first
        log.info("chat raced", extra={"fields": {"event": "chat_race", "task_id": f.task_id}})
        return

    with Session(engine) as s, s.begin():  # OutboundGuard: last check right before the provider call
        refused = OutboundGuard(settings, clock).check_at_send(s, is_real=provider.is_real, recipients=included)
        if refused is not None:
            r = s.get(ChatPost, row_id)
            r.state, r.reason, r.updated_utc = SKIPPED, f"not posted: {refused}", utcnow_naive()
            record_event(s, actor=AGENT, event_type="chat_skipped", sim_utc=sim, entity_type="task",
                         entity_id=f.task_id, after={"chat_post_id": row_id, "episode": f.episode}, reason=r.reason)
    if refused is not None:
        report.paused |= refused.startswith("global pause")
        report.skipped.append((f.task_id, refused))
        return
    names = _names(engine, included)
    chat = OutboundChat(topic=topic, members=tuple(ChatMember(m, names.get(m)) for m in included), body=body,
                        external_key=f"{KIND}:c{cycle}:{f.task_id}:{f.episode}", task_id=f.task_id)
    try:
        chat_id = provider.create_chat(chat)
        mid = provider.post_message(chat_id, body)
    except Exception as exc:  # we believe nothing usable was posted; never retried automatically
        with Session(engine) as s, s.begin():
            r = s.get(ChatPost, row_id)
            r.state, r.reason, r.updated_utc = FAILED, safe_error(exc), utcnow_naive()
            record_event(s, actor=AGENT, event_type="chat_failed", sim_utc=sim, entity_type="task",
                         entity_id=f.task_id, after={"chat_post_id": row_id, "episode": f.episode}, reason=r.reason)
        log.error("chat failed", extra={"fields": {"event": "chat_failed", "task_id": f.task_id,
                                                   "error": type(exc).__name__}})
        report.failed.append(f.task_id)
        return
    with Session(engine) as s, s.begin():
        r = s.get(ChatPost, row_id)
        r.state, r.chat_id, r.message_id, r.updated_utc = SENT, chat_id, mid, utcnow_naive()
        record_event(s, actor=AGENT, event_type="chat_posted", sim_utc=sim, entity_type="task", entity_id=f.task_id,
                     after={"chat_post_id": row_id, "episode": f.episode, "chat_id": chat_id, "members": included,
                            "excluded": excluded, "provider": provider.name},
                     reason=f"overdue more than {settings.teams_chat_overdue_min} min (FR-14)")
    log.info("chat posted", extra={"fields": {"event": "chat_posted", "task_id": f.task_id,
                                              "members": len(included), "provider": provider.name}})
    report.posted.append(f.task_id)


def _record(s: Session, row: ChatPost | None, f: ChatFacts, provider: ChatProvider, members_: list | tuple,
            excluded: dict, state: str, reason: str | None, topic: str, body: str, sim: datetime,
            event: bool = True) -> ChatPost:
    now = utcnow_naive()
    if row is None:
        row = ChatPost(task_id=f.task_id, episode=f.episode, kind=KIND, created_utc=now, sim_utc=sim,
                       members_json="[]", state=state)
        s.add(row)
    row.members_json, row.excluded_json = json.dumps(list(members_)), json.dumps(excluded) if excluded else None
    row.state, row.reason, row.provider, row.topic, row.body = state, reason, provider.name, topic, body
    row.sim_utc, row.updated_utc = sim, now
    s.flush()  # unique (task, episode, kind): IntegrityError if another process got there first
    if event:
        etype = "chat_dry_run" if state == DRY_RUN else "chat_skipped"
        record_event(s, actor=AGENT, event_type=etype, sim_utc=sim, entity_type="task", entity_id=f.task_id,
                     after={"chat_post_id": row.id, "episode": f.episode, "state": state, "excluded": excluded},
                     reason=reason)
        log.warning(etype, extra={"fields": {"event": etype, "task_id": f.task_id, "reason": reason}})
    return row


def _names(engine: Engine, emails: list[str]) -> dict[str, str | None]:
    with Session(engine) as s:
        return {p.email: p.name for p in s.scalars(select(Person).where(Person.email.in_(emails)))}


