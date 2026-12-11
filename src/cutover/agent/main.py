"""Agent entry point: `python -m cutover.agent.main`.

Every POLL_INTERVAL_SECONDS: write a heartbeat row, then (FR-06..08) act on
assignee replies (email, then Teams chat replies through the same pipeline), then (FR-05/FR-04/FR-11) send due follow-ups for overdue tasks,
then (FR-14) open the overdue group chats, then record the FR-11 forecast alert,
then (FR-03) email the assignees of newly ready tasks through the configured
MailProvider, then (FR-13) send the scheduled dashboard email when its slot is due. Replies come first so a "DONE" stops a reminder in the same tick
and a completion releases its successors in the same tick. Before all of that (Phase 11) the
agent executes the Test lab's pending control requests, so a reset or plan reload takes effect
before anything is read or sent in that tick.

WHY threading.Event for shutdown: `docker compose stop` sends SIGTERM. Waiting
on an Event (instead of time.sleep) lets the handler wake the loop at once, so we
finish the current tick cleanly and exit before Docker's 10 s SIGKILL.
"""

from __future__ import annotations

import logging
import os
import signal
import socket
import threading
from collections.abc import Callable

from sqlalchemy import Engine
from sqlalchemy.orm import Session

from cutover.adapters.chat_base import ChatProvider
from cutover.adapters.chat_factory import make_chat_provider
from cutover.adapters.llm import LLMClient, make_llm_client
from cutover.adapters.mail_base import MailProvider
from cutover.adapters.mail_factory import make_mail_provider
from cutover.adapters.plan_base import PlanSource
from cutover.adapters.plan_excel import ExcelPlanSource, make_plan_source
from cutover.agent.lease import LEASE_FACTOR, acquire, current_holder, new_holder_id, release
from cutover.clock import Clock, SimulatedClock
from cutover.config import Settings, get_settings
from cutover.db import (
    Heartbeat,
    get_state,
    init_db,
    make_engine,
    record_event,
    set_state,
    to_naive_utc,
    utcnow_naive,
)
from cutover.engine.allowlist import resolve_settings
from cutover.engine.control_requests import run_pending
from cutover.engine.dashboard_email import send_digest
from cutover.engine.followups import process_followups
from cutover.engine.forecast_alert import check_forecast
from cutover.engine.handlers import process_chat_replies, process_replies
from cutover.engine.overdue_chat import process_overdue_chats
from cutover.engine.plan_location import is_sharepoint
from cutover.engine.plan_writeback import run_writeback
from cutover.engine.plan_watch import check_plan_file, check_plan_source
from cutover.engine.summary import run_summaries
from cutover.engine.runtime_config import fail_closed
from cutover.engine.notifier import notify_ready
from cutover.engine.test_lab import HANDLERS as CONTROL_HANDLERS
from cutover.logging_setup import setup_logging

log = logging.getLogger("cutover.agent")


def tick(
    engine: Engine, clock: Clock, settings: Settings, loop_count: int, mailer: MailProvider | None = None,
    llm: LLMClient | None = None, plan_source: PlanSource | None = None, chat: ChatProvider | None = None,
) -> Heartbeat:
    """One loop iteration. Kept separate from run() so tests can call it directly."""
    base_plan_path = settings.plan_path
    settings = _tick_settings(engine, settings)
    plan_source = _tick_plan_source(plan_source, base_plan_path, settings)
    sim_now = clock.now()
    hb = Heartbeat(
        real_utc=utcnow_naive(),
        simulated_utc=to_naive_utc(sim_now),
        host=socket.gethostname(),
        pid=os.getpid(),
        loop_count=loop_count,
    )
    with Session(engine, expire_on_commit=False) as s:
        s.add(hb)
        s.commit()
    log.info(
        "heartbeat",
        extra={
            "fields": {
                "event": "heartbeat",
                "loop": loop_count,
                "simulated_at": sim_now.isoformat(),
                "dry_run": settings.dry_run,
                "mail_provider": settings.mail_provider,
            }
        },
    )
    steps: list[tuple[str, Callable[[], None]]] = [
        # first: a reset or plan reload must take effect before anything is read or sent this tick
        ("control_requests", lambda: _log_requests(run_pending(engine, settings, clock, CONTROL_HANDLERS))),
    ]
    plan_path = getattr(plan_source, "path", None)
    if is_sharepoint(settings):  # v0.26: SharePoint through Graph, polled at most every plan.poll_seconds
        steps.append(("plan_reload", lambda: check_plan_source(engine, settings, clock)))
    elif plan_path is not None:  # first: replies and follow-ups then see the current plan
        steps.append(("plan_reload", lambda: check_plan_file(engine, settings, clock, plan_path)))
    if mailer is not None and llm is not None:
        steps.append(("replies", lambda: _log_replies(process_replies(engine, mailer, llm, settings, clock,
                                                                      plan_source))))
    if chat is not None and mailer is not None and llm is not None:  # Teams replies: the same pipeline
        steps.append(("chat_replies", lambda: _log_replies(process_chat_replies(
            engine, chat, mailer, llm, settings, clock, plan_source))))
    # Phase 12: Auto summary tasks complete (or go on hold) before follow-ups and ready emails,
    # so a released successor is emailed in this same tick and a done group is never chased.
    steps.append(("summaries", lambda: _log_summaries(run_summaries(engine, clock, plan_source))))
    if is_sharepoint(settings):  # v0.26: the ONE SharePoint writer (does nothing unless write-back is on)
        steps.append(("plan_writeback", lambda: _log_writeback(run_writeback(engine, settings, clock))))
    if mailer is not None:
        steps.append(("followups", lambda: _log_followups(process_followups(engine, mailer, settings, clock))))
    if chat is not None:
        steps.append(("overdue_chats", lambda: _log_chats(process_overdue_chats(engine, chat, settings, clock))))
    steps.append(("forecast", lambda: check_forecast(engine, settings, clock)))  # FR-11 audit event
    if mailer is not None:
        steps.append(("notify_ready", lambda: _log_ready(notify_ready(engine, mailer, settings, clock))))
        steps.append(("dashboard_email", lambda: _log_digest(send_digest(engine, mailer, settings, clock))))
    for name, step in steps:
        run_step(engine, clock, name, step)
    return hb


def _tick_settings(engine: Engine, base: Settings) -> Settings:
    """v0.23: this tick's Settings with the EFFECTIVE allow-list (engine/allowlist.resolve_settings; the
    same object when no Admin upload is in force). If it cannot be read, FAIL CLOSED: an empty allow-list
    for this tick (nothing sent, no reply processed), never the possibly wider .env list."""
    try:
        with Session(engine) as s:
            return resolve_settings(s, base)
    except Exception:  # noqa: BLE001 - DB busy: the next tick retries
        log.error("allow-list unreadable: nothing sent this tick", exc_info=True,
                  extra={"fields": {"event": "allowlist_unreadable"}})
        return fail_closed(base)


def _log_writeback(result) -> None:  # noqa: ANN001 - WritebackResult | None
    if result is not None and result.state in ("written", "conflict", "failed"):
        log.info("plan write-back", extra={"fields": {"event": "plan_writeback", "state": result.state,
                                                      "cells": result.cells, "tasks": len(result.tasks)}})


def _tick_plan_source(plan_source: PlanSource | None, base_plan_path: str, settings: Settings) -> PlanSource | None:
    """v0.24: the Excel plan source of the file IN FORCE this tick (engine/plan_location). Unchanged object when
    the plan path is the one the agent started with (nothing set in the Admin tab: exactly as before).
    v0.26: None under a SharePoint source: no per-event local write-back (the plan_writeback step writes)."""
    if is_sharepoint(settings):
        return None
    if isinstance(plan_source, ExcelPlanSource) and settings.plan_path != base_plan_path:
        return make_plan_source(settings)
    return plan_source


def run_step(engine: Engine, clock: Clock, name: str, step: Callable[[], None]) -> bool:
    """Run one step of the tick in isolation (Phase 9, H2).

    WHY: a step that fails on every tick (bad data, a provider outage) must not stop the
    steps after it: ready emails and the digest still go out. Each step is idempotent, so
    the next tick simply retries it. The failure is audited ONCE per (step, error class)
    and the recovery once, instead of an event every POLL_INTERVAL_SECONDS. Only the
    error class is recorded: exception text can contain email content (golden rule 8).
    """
    key = f"step_error:{name}"
    try:
        step()
    except Exception as exc:  # noqa: BLE001 - isolate; the loop must survive
        err = type(exc).__name__
        log.error("step failed", exc_info=True, extra={"fields": {"event": "step_failed", "step": name,
                                                                  "error": err}})
        try:
            with Session(engine) as s, s.begin():
                if get_state(s, key) != err:
                    set_state(s, key, err)
                    record_event(s, actor="agent", event_type="step_failed", sim_utc=to_naive_utc(clock.now()),
                                 entity_type="agent", entity_id=name, after={"error": err},
                                 reason=f"{name} failed with {err}; retried every tick")
        except Exception:  # noqa: BLE001 - the DB itself may be the problem
            log.error("step failure not recorded", extra={"fields": {"event": "step_failed_unrecorded",
                                                                     "step": name}})
        return False
    try:
        with Session(engine) as s, s.begin():
            if get_state(s, key):
                set_state(s, key, "")
                record_event(s, actor="agent", event_type="step_recovered", sim_utc=to_naive_utc(clock.now()),
                             entity_type="agent", entity_id=name, reason=f"{name} works again")
                log.info("step recovered", extra={"fields": {"event": "step_recovered", "step": name}})
    except Exception:  # noqa: BLE001
        log.error("step recovery not recorded", extra={"fields": {"event": "step_recovery_unrecorded", "step": name}})
    return True


def _log_summaries(actions) -> None:  # noqa: ANN001
    if actions:
        log.info("summaries", extra={"fields": {"event": "summaries",
                                                "changed": [(a.task_id, a.kind) for a in actions]}})


def _log_requests(ids: list[int]) -> None:
    if ids:
        log.info("control requests", extra={"fields": {"event": "control_requests", "ran": ids}})


def _log_replies(rr) -> None:  # noqa: ANN001
    if rr.anything_new():
        log.info("replies", extra={"fields": {
            "event": "replies", "processed": rr.processed, "llm_calls": rr.llm_calls,
            "plan_errors": rr.plan_errors, "sent": rr.notify.sent,
            "skipped": [t for t, _ in rr.notify.skipped], "failed": rr.notify.failed}})


def _log_followups(fr) -> None:  # noqa: ANN001
    if fr.anything_new():
        log.info("followups", extra={"fields": {
            "event": "followups", "fired": fr.fired, "skipped": [t for t, _ in fr.notify.skipped],
            "failed": fr.notify.failed, "auto_paused": fr.notify.auto_paused}})


def _log_chats(cr) -> None:  # noqa: ANN001
    if cr.anything_new():
        log.info("overdue_chats", extra={"fields": {
            "event": "overdue_chats", "posted": cr.posted, "skipped": [t for t, _ in cr.skipped],
            "dry_run": cr.dry_run, "failed": cr.failed, "auto_paused": cr.auto_paused}})


def _log_ready(rep) -> None:  # noqa: ANN001
    if rep.anything_new():  # quiet when nothing happened: no log line every loop
        log.info("notifications", extra={"fields": {
            "event": "notifications", "sent": rep.sent, "skipped": [t for t, _ in rep.skipped],
            "dry_run": rep.dry_run, "failed": rep.failed, "auto_paused": rep.auto_paused}})


def _log_digest(dr) -> None:  # noqa: ANN001
    if dr.anything_new():
        log.info("dashboard_email", extra={"fields": {
            "event": "dashboard_email", "slot": dr.created, "sent": len(dr.notify.sent),
            "skipped": [r for r, _ in dr.notify.skipped], "dry_run": len(dr.notify.dry_run),
            "failed": len(dr.notify.failed), "auto_paused": dr.notify.auto_paused}})


def run() -> None:
    settings = get_settings()
    setup_logging(secrets=(settings.anthropic_api_key.get_secret_value(), settings.mail_password.get_secret_value(),
                           settings.ui_admin_password.get_secret_value(), settings.admin_password.get_secret_value(),
                           settings.secrets_encryption_key.get_secret_value()))
    engine = make_engine(settings.database_url)
    init_db(engine)
    clock = SimulatedClock(engine, settings.tz)
    mailer = make_mail_provider(settings, engine, clock)
    chat = make_chat_provider(settings, engine, clock)
    llm = make_llm_client(settings)
    plan_source = make_plan_source(settings)
    if not settings.anthropic_api_key.get_secret_value():
        log.warning("no ANTHROPIC_API_KEY", extra={"fields": {
            "event": "llm_not_configured",
            "effect": "replies that need reading cannot be classified and go On Hold - Manager"}})

    stop = threading.Event()

    def _handle_signal(signum: int, _frame: object) -> None:
        log.info("signal received", extra={"fields": {"event": "signal", "signal": signum}})
        stop.set()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    log.info(
        "agent starting",
        extra={
            "fields": {
                "event": "startup",
                "poll_interval_seconds": settings.poll_interval_seconds,
                "dry_run": settings.dry_run,
                "mail_provider": settings.mail_provider,
                "chat_provider": settings.chat_provider,
            }
        },
    )

    holder = new_holder_id()
    ttl = LEASE_FACTOR * settings.poll_interval_seconds
    standby = False
    loop_count = 0
    while not stop.is_set():
        try:
            leader = acquire(engine, holder, ttl)
        except Exception:  # noqa: BLE001 - DB busy/unreachable: try again next poll
            log.error("lease check failed", exc_info=True, extra={"fields": {"event": "lease_error"}})
            leader = False
        if not leader:
            if not standby:
                log.warning("another agent holds the lease: standby", extra={"fields": {
                    "event": "standby", "holder": current_holder(engine)[0]}})
            standby = True
            stop.wait(settings.poll_interval_seconds)
            continue
        if standby:
            log.info("lease acquired: active", extra={"fields": {"event": "active"}})
        standby = False
        loop_count += 1
        try:
            tick(engine, clock, settings, loop_count, mailer, llm, plan_source, chat)
        except Exception:  # keep the agent alive; next tick may succeed (e.g. DB busy)
            log.error("tick failed", exc_info=True, extra={"fields": {"event": "tick_error", "loop": loop_count}})
        stop.wait(settings.poll_interval_seconds)

    try:
        release(engine, holder)
    except Exception:  # noqa: BLE001 - the lease simply expires
        log.warning("lease not released", extra={"fields": {"event": "lease_release_failed"}})
    engine.dispose()
    log.info("agent stopped", extra={"fields": {"event": "shutdown", "loops": loop_count}})


if __name__ == "__main__":
    run()
