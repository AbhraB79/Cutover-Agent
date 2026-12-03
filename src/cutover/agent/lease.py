"""Single agent instance (Phase 9, H3): a lease row in app_state.

WHY a DB lease and not a file lock: it works the same on SQLite and PostgreSQL and
across hosts (Azure), and the UI can show who holds it. Two agents would mostly be
stopped by the unique keys, but replies, plan write-back and LLM calls would still run
twice, so only the lease holder ticks; any other instance waits in standby.

The lease is renewed every tick and expires after LEASE_FACTOR x POLL_INTERVAL_SECONDS of
REAL time (not simulated: time travel must never steal it). Claiming is a compare-and-swap
UPDATE on the old value (or an INSERT for the first claim), so two agents racing for an
expired lease cannot both win.
"""

from __future__ import annotations

import json
import os
import socket
import uuid
from datetime import datetime, timedelta

from sqlalchemy import Engine, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from cutover.db import AppState, utcnow_naive

LEASE_KEY = "agent_lease"
LEASE_FACTOR = 3


def new_holder_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


def _parse(value: str | None) -> tuple[str | None, datetime | None]:
    try:
        d = json.loads(value or "")
        return d.get("holder"), datetime.fromisoformat(d["expires"])
    except (ValueError, KeyError, TypeError):
        return None, None


def acquire(engine: Engine, holder: str, ttl_seconds: float, now: datetime | None = None) -> bool:
    """Take or renew the lease. True = this instance may run the tick."""
    now = now or utcnow_naive()
    new = json.dumps({"holder": holder, "expires": (now + timedelta(seconds=ttl_seconds)).isoformat()})
    with Session(engine) as s:
        row = s.get(AppState, LEASE_KEY)
        old = row.value if row is not None else None
    if old is None:
        try:
            with Session(engine) as s, s.begin():
                s.add(AppState(key=LEASE_KEY, value=new, updated_utc=now))
            return True
        except IntegrityError:  # another agent inserted first
            return False
    current, expires = _parse(old)
    if current != holder and expires is not None and expires > now:
        return False  # someone else holds a live lease
    with Session(engine) as s, s.begin():
        res = s.execute(update(AppState).where(AppState.key == LEASE_KEY, AppState.value == old)
                        .values(value=new, updated_utc=now))
        return res.rowcount == 1


def release(engine: Engine, holder: str) -> None:
    """Give the lease up on clean shutdown so a replacement starts at once."""
    with Session(engine) as s, s.begin():
        row = s.get(AppState, LEASE_KEY)
        if row is not None and _parse(row.value)[0] == holder:
            row.value = json.dumps({"holder": None, "expires": utcnow_naive().isoformat()})
            row.updated_utc = utcnow_naive()


def current_holder(engine: Engine, now: datetime | None = None) -> tuple[str | None, datetime | None, bool]:
    """(holder, expires, alive) for the Status page / health check."""
    now = now or utcnow_naive()
    with Session(engine) as s:
        row = s.get(AppState, LEASE_KEY)
        holder, expires = _parse(row.value if row else None)
    return holder, expires, bool(holder and expires and expires > now)
