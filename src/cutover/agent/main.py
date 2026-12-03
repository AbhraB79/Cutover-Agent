"""Agent entry point: `python -m cutover.agent.main`.

Every POLL_INTERVAL_SECONDS: write a heartbeat row, then (FR-06..08) act on
assignee replies, then (FR-05/FR-04/FR-11) send due follow-ups for overdue tasks,
then (FR-14) open the overdue group chats, then record the FR-11 forecast alert,
then (FR-03) email the assignees of newly ready tasks through the configured
MailProvider, then (FR-13) send the scheduled dashboard email when its slot is due. Replies come first so a "DONE" stops a reminder in the same tick
and a completion releases its successors in the same tick.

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

from sqlalchemy import Engine
from sqlalchemy.orm import Session

from cutover.adapters.chat_base import ChatProvider
from cutover.adapters.chat_factory import make_chat_provider
from cutover.adapters.llm import LLMClient, make_llm_client
from cutover.adapters.mail_base import MailProvider
from cutover.adapters.mail_factory import make_mail_provider
from cutover.adapters.plan_base import PlanSource
from cutover.adapters.plan_excel import ExcelPlanSource
from cutover.clock import Clock, SimulatedClock
from cutover.config import Settings, get_settings
from cutover.db import Heartbeat, init_db, make_engine, to_naive_utc, utcnow_naive
from cutover.engine.dashboard_email import send_digest
from cutover.engine.followups import process_followups
from cutover.engine.forecast_alert import check_forecast
from cutover.engine.handlers import process_replies
from cutover.engine.overdue_chat import process_overdue_chats
from cutover.engine.notifier import notify_ready
from cutover.logging_setup import setup_logging

log = logging.getLogger("cutover.agent")


def tick(
    engine: Engine, clock: Clock, settings: Settings, loop_count: int, mailer: MailProvider | None = None,
    llm: LLMClient | None = None, plan_source: PlanSource | None = None, chat: ChatProvider | None = None,
) -> Heartbeat:
    """One loop iteration. Kept separate from run() so tests can call it directly."""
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
    if mailer is not None and llm is not None:
        rr = process_replies(engine, mailer, llm, settings, clock, plan_source)
        if rr.anything_new():
            log.info("replies", extra={"fields": {
                "event": "replies", "processed": rr.processed, "llm_calls": rr.llm_calls,
                "plan_errors": rr.plan_errors, "sent": rr.notify.sent,
                "skipped": [t for t, _ in rr.notify.skipped], "failed": rr.notify.failed,
            }})
    if mailer is not None:
        fr = process_followups(engine, mailer, settings, clock)
        if fr.anything_new():
            log.info("followups", extra={"fields": {
                "event": "followups", "fired": fr.fired, "skipped": [t for t, _ in fr.notify.skipped],
                "failed": fr.notify.failed, "auto_paused": fr.notify.auto_paused,
            }})
    if chat is not None:
        cr = process_overdue_chats(engine, chat, settings, clock)
        if cr.anything_new():
            log.info("overdue_chats", extra={"fields": {
                "event": "overdue_chats", "posted": cr.posted, "skipped": [t for t, _ in cr.skipped],
                "dry_run": cr.dry_run, "failed": cr.failed, "auto_paused": cr.auto_paused}})
    check_forecast(engine, settings, clock)  # FR-11 audit event when the slip crosses the threshold
    if mailer is not None:
        rep = notify_ready(engine, mailer, settings, clock)
        if rep.anything_new():  # quiet when nothing happened: no log line every loop
            log.info("notifications", extra={"fields": {
                "event": "notifications", "sent": rep.sent, "skipped": [t for t, _ in rep.skipped],
                "dry_run": rep.dry_run, "failed": rep.failed, "auto_paused": rep.auto_paused,
            }})
        dr = send_digest(engine, mailer, settings, clock)  # FR-13: at most one per slot
        if dr.anything_new():
            log.info("dashboard_email", extra={"fields": {
                "event": "dashboard_email", "slot": dr.created, "sent": len(dr.notify.sent),
                "skipped": [r for r, _ in dr.notify.skipped], "dry_run": len(dr.notify.dry_run),
                "failed": len(dr.notify.failed), "auto_paused": dr.notify.auto_paused}})
    return hb


def run() -> None:
    settings = get_settings()
    setup_logging()
    engine = make_engine(settings.database_url)
    init_db(engine)
    clock = SimulatedClock(engine, settings.tz)
    mailer = make_mail_provider(settings, engine, clock)
    chat = make_chat_provider(settings, engine, clock)
    llm = make_llm_client(settings)
    plan_source = ExcelPlanSource(settings.plan_path)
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

    loop_count = 0
    while not stop.is_set():
        loop_count += 1
        try:
            tick(engine, clock, settings, loop_count, mailer, llm, plan_source, chat)
        except Exception:  # keep the agent alive; next tick may succeed (e.g. DB busy)
            log.exception("tick failed", extra={"fields": {"event": "tick_error", "loop": loop_count}})
        stop.wait(settings.poll_interval_seconds)

    engine.dispose()
    log.info("agent stopped", extra={"fields": {"event": "shutdown", "loops": loop_count}})


if __name__ == "__main__":
    run()
