"""Measurements for the load harness. Everything here is read-only towards the product (it only wraps or reads)."""

from __future__ import annotations

import math
import statistics
import time
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field

from sqlalchemy import Engine, event, func, select
from sqlalchemy.orm import Session

from cutover.db import ChatReply, Event, Interpretation, Message, Notification, current_cycle_id


def percentile(values: list[float], p: float) -> float | None:
    """Nearest-rank percentile (p in 0..100); None for no values."""
    if not values:
        return None
    ordered = sorted(values)
    k = max(0, min(len(ordered) - 1, math.ceil(p / 100 * len(ordered)) - 1))
    return ordered[k]


@dataclass
class DbStats:
    """Statement count and time, and 'database is locked' errors, on engines the harness created.
    SQLite's busy wait happens inside a statement, so statement time includes lock waits (not separable)."""

    statements: int = 0
    statement_seconds: float = 0.0
    locked_errors: int = 0

    def attach(self, engine: Engine) -> None:
        @event.listens_for(engine, "before_cursor_execute")
        def _before(conn, *_a) -> None:  # noqa: ANN001
            conn.info.setdefault("_lt_t0", []).append(time.perf_counter())

        @event.listens_for(engine, "after_cursor_execute")
        def _after(conn, *_a) -> None:  # noqa: ANN001
            stack = conn.info.get("_lt_t0")
            if stack:
                self.statements += 1
                self.statement_seconds += time.perf_counter() - stack.pop()

        @event.listens_for(engine, "handle_error")
        def _error(ctx) -> None:  # noqa: ANN001
            stack = ctx.connection.info.get("_lt_t0") if ctx.connection is not None else None
            if stack:
                stack.pop()
            if "database is locked" in str(ctx.original_exception).lower():
                self.locked_errors += 1

    def as_dict(self) -> dict:
        return {"db_statements": self.statements, "db_statement_s": round(self.statement_seconds, 3),
                "db_locked": self.locked_errors}


@dataclass
class StepTimes:
    """Per-step wall time of agent ticks, by wrapping agent.main.run_step (the product function is called as is)."""

    times: dict[str, list[float]] = field(default_factory=lambda: defaultdict(list))
    failures: dict[str, int] = field(default_factory=lambda: defaultdict(int))

    @contextmanager
    def patched(self) -> Iterator[None]:
        import cutover.agent.main as agent_main

        original = agent_main.run_step

        def timed_run_step(engine, clock, name, step):  # noqa: ANN001, ANN202
            t0 = time.perf_counter()
            ok = original(engine, clock, name, step)
            self.times[name].append(time.perf_counter() - t0)
            if not ok:
                self.failures[name] += 1
            return ok

        agent_main.run_step = timed_run_step
        try:
            yield
        finally:
            agent_main.run_step = original

    def last(self, name: str) -> float:
        return self.times[name][-1] if self.times.get(name) else 0.0

    def total(self, name: str) -> float:
        return sum(self.times.get(name, []))

    def summary(self) -> dict:
        return {name: {"n": len(v), "total_s": round(sum(v), 3), "max_s": round(max(v), 3),
                       "median_s": round(statistics.median(v), 3)} for name, v in self.times.items() if v}


def pending_replies(engine: Engine) -> int:
    """Inbound email + Teams replies of the current test cycle without an interpretation (= not processed)."""
    with Session(engine) as s:
        cycle = current_cycle_id(s)
        done = select(Interpretation.message_id)
        mails = s.scalar(select(func.count()).select_from(Message).where(
            Message.direction == "in", Message.cycle_id == cycle, Message.message_id.not_in(done))) or 0
        chats = s.scalar(select(func.count()).select_from(ChatReply).where(
            ChatReply.cycle_id == cycle, ChatReply.message_id.not_in(done))) or 0
    return mails + chats


def ready_emails_sent(engine: Engine) -> int:
    with Session(engine) as s:
        return s.scalar(select(func.count()).select_from(Notification).where(
            Notification.kind == "ready", Notification.state.in_(("sent", "dry_run")))) or 0


def integrity(engine: Engine, message_ids: list[str]) -> dict:
    """Lost replies, duplicate actions and reply ages for the injected messages."""
    ids = set(message_ids)
    with Session(engine) as s:
        interps = {i.message_id: i for i in s.scalars(select(Interpretation).where(Interpretation.message_id.in_(ids)))}
        arrived = dict(s.execute(select(Message.message_id, Message.real_utc).where(Message.message_id.in_(ids))).all())
        arrived |= dict(s.execute(select(ChatReply.message_id, ChatReply.real_utc)
                                  .where(ChatReply.message_id.in_(ids))).all())
        dup_keys = s.execute(select(func.count()).select_from(Notification).group_by(
            Notification.cycle_id, Notification.task_id, Notification.kind, Notification.recipient,
            Notification.sequence).having(func.count() > 1)).all()
        dup_events = s.execute(select(Event.entity_id).where(Event.event_type == "reply_processed",
                                                             Event.entity_id.in_(ids))
                               .group_by(Event.entity_id).having(func.count() > 1)).all()
        decisions: dict[str, int] = defaultdict(int)
        for i in interps.values():
            decisions[i.decision] += 1
    ages = [(interps[m].real_utc - arrived[m]).total_seconds() for m in interps if m in arrived]
    return {
        "lost": len(ids - set(interps)), "duplicates": len(dup_keys) + len(dup_events),
        "reply_age_p50_s": _r(percentile(ages, 50)), "reply_age_p95_s": _r(percentile(ages, 95)),
        "reply_age_max_s": _r(max(ages) if ages else None), "decisions": dict(decisions),
    }


def _r(v: float | None) -> float | None:
    return None if v is None else round(v, 3)


# --- the human-readable table -------------------------------------------------------------------------------

LABELS = {
    "tasks": "tasks", "import_s": "plan import (s)", "idle_tick_s": "idle tick (s)",
    "snapshot_cm_s": "snapshot, Cutover Manager (s)", "snapshot_assignee_s": "snapshot, Assignee (s)",
    "ready_emails": "ready emails in the wave", "notify_step_s": "notify_ready step (s)",
    "ready_emails_per_min": "ready emails per minute", "first_tick_s": "first tick (s)",
    "replies": "replies injected", "queue_clear_s": "queue cleared after (s)",
    "overhead_per_reply_s": "code overhead per reply (s)", "model_calls_per_reply": "model calls per reply",
    "reply_age_p50_s": "reply age p50 (s)", "reply_age_p95_s": "reply age p95 (s)", "max_tick_s": "longest tick (s)",
    "button_response_s": "UI button response (s)", "agent_s": "agent tick in the race (s)",
    "lost": "lost replies", "duplicates": "duplicate actions", "db_locked": "'database is locked' errors",
    "db_statement_s": "DB statement time incl. lock waits (s)", "step_failures": "failed agent steps",
}


def render_table(results: dict, checks: list[dict] | None = None) -> str:
    verdict = {(c["scenario"], c["metric"]): c for c in checks or []}
    lines = []
    for name, res in results.items():
        lines.append(f"== {name} (runs: {res['runs_count']}, median shown)")
        for key, label in LABELS.items():
            if key in res["median"] and res["median"][key] is not None:
                c = verdict.get((name, key))
                mark = f"   [{'PASS' if c['pass'] else 'FAIL'} <= {c['target']}]" if c else ""
                lines.append(f"  {label:<42} {res['median'][key]:>12}{mark}")
    return "\n".join(lines)
