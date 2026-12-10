"""OutboundGuard: the ONE place that decides whether a message may leave (golden rule 6).

Every send path (ready notifications, follow-ups, reply-driven emails, the dashboard
digest, FR-14 chats, Resend and tools/test_mailbox) asks the same class, in two steps:

1. check_reserve() - before a notifications / chat_posts row is reserved. All rules:
   idempotency (key already handled), global pause, recipient present and in
   the EFFECTIVE allow-list (engine/allowlist.py: Admin upload, else ALLOWLIST_EMAILS; exact,
   case-insensitive, read live from the DB), and for REAL providers: DRY_RUN, a zero
   simulated-clock offset and the hourly cap. Reaching the cap is a circuit breaker:
   the caller calls trip(), which pauses the agent and writes an audit event; the UI
   shows a red banner until the Cutover Manager resumes.
2. check_at_send() - right before the provider call, in a fresh transaction, because
   the Cutover Manager may have paused (or settings changed) since the reservation.
   tests/test_outbound_guard.py checks statically that only notifier.deliver() and
   overdue_chat._post() call a provider, and that they call this first.

The guard only DECIDES; callers record the outcome on their own row (notification or
chat post) with an audit event, because each row type stores it differently. The hourly
cap is not re-checked at send time: the reservation already counts toward it.

WHY the mock is exempt from DRY_RUN / clock offset / cap: it never delivers anything,
and the simulated clock exists to demo the mock (approved Phase 3 decision). The
allow-list and pause apply to every provider.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from cutover.clock import Clock
from cutover.config import Settings
from cutover.db import (
    PAUSE_CAUSE_CIRCUIT_BREAKER,
    PAUSE_CAUSE_KEY,
    ChatPost,
    Notification,
    is_paused,
    record_event,
    set_paused,
    set_state,
    utcnow_naive,
)
from cutover.engine.allowlist import effective_allowlist

# Row states (shared by notifications and chat_posts) that mean "already handled":
# never sent again automatically (golden rule 5).
HANDLED_STATES = frozenset({"reserved", "sent", "failed"})
_COUNTED_STATES = ("sent", "reserved")  # in flight counts too: a batch reserves before delivering
NO_RECIPIENT = "no recipient address (for the Cutover Manager: set CUTOVER_MANAGER_EMAIL)"
NOT_ALLOWLISTED = "recipient not in ALLOWLIST_EMAILS; not sent"
DRY_RUN_REASON = "DRY_RUN is on"


class Verdict(StrEnum):
    SEND = "send"
    DUPLICATE = "duplicate"  # the idempotency key was already handled: do nothing, record nothing new
    PAUSED = "paused"        # global pause: nothing leaves, nothing recorded
    SKIP = "skip"            # refused; the caller records the reason once per key
    DRY_RUN = "dry_run"      # real provider with DRY_RUN on: store what WOULD be sent
    TRIP = "trip"            # hourly cap reached: caller must call trip() (circuit breaker)


@dataclass(frozen=True)
class GuardDecision:
    verdict: Verdict
    reason: str | None = None

    @property
    def allowed(self) -> bool:
        return self.verdict == Verdict.SEND

    @property
    def auto_pause(self) -> bool:
        return self.verdict == Verdict.TRIP


def is_allowlisted(recipient: str | None, settings: Settings) -> bool:
    """Exact address match (case-insensitive); no domains or wildcards. `settings` must come from
    engine.allowlist.resolve_settings() (agent tick, UI, CLIs), so its list IS the effective one."""
    return bool(recipient) and recipient.strip().lower() in settings.allowlist_emails


def clock_offset(clock: Clock) -> timedelta:
    """SimulatedClock exposes offset(); a plain clock is real time."""
    get = getattr(clock, "offset", None)
    return get() if callable(get) else timedelta(0)


class OutboundGuard:
    """All outbound rules in one class. Cheap to build: create one per call site."""

    def __init__(self, settings: Settings, clock: Clock) -> None:
        self._settings = settings
        self._clock = clock

    def is_allowlisted(self, recipient: str | None, s: Session | None = None) -> bool:
        """With a session: the LIVE effective list (v0.23: an Admin upload or revert counts at once)."""
        if s is None:
            return is_allowlisted(recipient, self._settings)
        return effective_allowlist(s, self._settings).contains(recipient)

    def check_reserve(self, s: Session, *, is_real: bool, recipient: str | None,
                      existing_state: str | None = None) -> GuardDecision:
        """Every rule, in order, inside the caller's transaction (before reserving a row)."""
        if existing_state in HANDLED_STATES:
            return GuardDecision(Verdict.DUPLICATE, f"notification already {existing_state}")
        if is_paused(s):
            return GuardDecision(Verdict.PAUSED, "global pause is on")
        if not recipient:
            return GuardDecision(Verdict.SKIP, NO_RECIPIENT)
        if not self.is_allowlisted(recipient, s):
            return GuardDecision(Verdict.SKIP, NOT_ALLOWLISTED)
        if is_real:
            if self._settings.dry_run:
                return GuardDecision(Verdict.DRY_RUN, DRY_RUN_REASON)
            offset = clock_offset(self._clock)
            if offset != timedelta(0):
                return GuardDecision(Verdict.SKIP, f"simulated clock offset is {offset}; real sends need real time")
            sent = self.sent_last_hour(s)
            cap = self._settings.max_outbound_per_hour
            if sent >= cap:
                return GuardDecision(Verdict.TRIP, f"circuit breaker: MAX_OUTBOUND_PER_HOUR={cap} reached "
                                                   f"({sent} sent in the last hour); agent paused")
        return GuardDecision(Verdict.SEND)

    def check_at_send(self, s: Session, *, is_real: bool, recipients: list[str] | tuple[str, ...]) -> str | None:
        """Last check right before the provider call. None = go; otherwise why not."""
        if is_paused(s):
            return "global pause is on (set after the message was queued)"
        allowed = effective_allowlist(s, self._settings)
        if any(not allowed.contains(r) for r in recipients):
            return "recipient not in ALLOWLIST_EMAILS (changed after the message was queued)"
        if is_real:
            if self._settings.dry_run:
                return DRY_RUN_REASON
            if clock_offset(self._clock) != timedelta(0):
                return "simulated clock offset is not zero; real sends need real time"
        return None

    def sent_last_hour(self, s: Session) -> int:
        """Real outbound in the last REAL hour: emails plus chat posts. One budget for
        everything that reaches real people (MAX_OUTBOUND_PER_HOUR)."""
        since = utcnow_naive() - timedelta(hours=1)
        return real_mails_last_hour(s, since) + real_chats_last_hour(s, since)

    def trip(self, s: Session, reason: str, *, actor: str, sim_utc: datetime) -> None:
        """Circuit breaker: pause the agent, audit it, and mark the pause so the UI shows
        the red banner until the Cutover Manager resumes (resume clears the mark)."""
        record_event(s, actor=actor, event_type="circuit_breaker_tripped", sim_utc=sim_utc, entity_type="control",
                     entity_id="max_outbound_per_hour",
                     after={"max_outbound_per_hour": self._settings.max_outbound_per_hour}, reason=reason)
        set_paused(s, True, actor=actor, reason=reason, sim_utc=sim_utc)
        set_state(s, PAUSE_CAUSE_KEY, PAUSE_CAUSE_CIRCUIT_BREAKER)


def real_mails_last_hour(s: Session, since: datetime) -> int:
    return s.scalar(select(func.count()).select_from(Notification).where(
        Notification.provider != "mock", Notification.state.in_(_COUNTED_STATES),
        Notification.updated_utc >= since)) or 0


def real_chats_last_hour(s: Session, since: datetime) -> int:
    return s.scalar(select(func.count()).select_from(ChatPost).where(
        ChatPost.provider != "mock", ChatPost.state.in_(_COUNTED_STATES), ChatPost.updated_utc >= since)) or 0
