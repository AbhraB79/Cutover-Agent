"""Agent entry point: `python -m cutover.agent.main`.

Phase 0 only proves the loop works: every POLL_INTERVAL_SECONDS write a
heartbeat row and log one JSON line. Cutover work will plug into tick() later.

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

from cutover.clock import Clock, SimulatedClock
from cutover.config import Settings, get_settings
from cutover.db import Heartbeat, init_db, make_engine, to_naive_utc, utcnow_naive
from cutover.logging_setup import setup_logging

log = logging.getLogger("cutover.agent")


def tick(engine: Engine, clock: Clock, settings: Settings, loop_count: int) -> Heartbeat:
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
    return hb


def run() -> None:
    settings = get_settings()
    setup_logging()
    engine = make_engine(settings.database_url)
    init_db(engine)
    clock = SimulatedClock(engine, settings.tz)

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
            }
        },
    )

    loop_count = 0
    while not stop.is_set():
        loop_count += 1
        try:
            tick(engine, clock, settings, loop_count)
        except Exception:  # keep the agent alive; next tick may succeed (e.g. DB busy)
            log.exception("tick failed", extra={"fields": {"event": "tick_error", "loop": loop_count}})
        stop.wait(settings.poll_interval_seconds)

    engine.dispose()
    log.info("agent stopped", extra={"fields": {"event": "shutdown", "loops": loop_count}})


if __name__ == "__main__":
    run()
