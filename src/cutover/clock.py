"""Injectable time source.

WHY: cutover rules are all about time (overdue, reminders, escalation steps).
If engine code called datetime.now() directly we could neither unit-test it nor
demo a 2-day cutover in 20 minutes. Engine code receives a Clock instead.

SimulatedClock = real time + an offset stored in the database, so the UI can
"move time forward" and the agent (a separate process) sees it immediately.
An offset of zero means real time; real email sending will require zero offset.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Protocol
from zoneinfo import ZoneInfo

from sqlalchemy import Engine
from sqlalchemy.orm import Session

from cutover.db import get_state, set_state

CLOCK_OFFSET_KEY = "clock_offset_seconds"


class Clock(Protocol):
    def now(self) -> datetime:
        """Current time, timezone-aware."""
        ...


class SystemClock:
    """Real wall-clock time in the configured timezone."""

    def __init__(self, tz: ZoneInfo) -> None:
        self._tz = tz

    def now(self) -> datetime:
        return datetime.now(UTC).astimezone(self._tz)


class SimulatedClock:
    """Real time shifted by a DB-stored offset (read on every call so a change
    made in the UI is picked up by the agent without restarting)."""

    def __init__(self, engine: Engine, tz: ZoneInfo, base: Clock | None = None) -> None:
        self._engine = engine
        self._tz = tz
        self._base = base or SystemClock(tz)

    def offset(self) -> timedelta:
        with Session(self._engine) as s:
            raw = get_state(s, CLOCK_OFFSET_KEY, "0")
        return timedelta(seconds=float(raw or 0))

    def now(self) -> datetime:
        return (self._base.now() + self.offset()).astimezone(self._tz)

    def is_simulated(self) -> bool:
        return self.offset() != timedelta(0)

    def advance(self, delta: timedelta) -> timedelta:
        """Move simulated time forward (never backward: rules assume time is monotonic)."""
        if delta < timedelta(0):
            raise ValueError("cannot move time backwards; use reset() to return to real time")
        return self._write(self.offset() + delta)

    def reset(self) -> timedelta:
        return self._write(timedelta(0))

    def _write(self, new_offset: timedelta) -> timedelta:
        with Session(self._engine) as s:
            set_state(s, CLOCK_OFFSET_KEY, str(new_offset.total_seconds()))
            s.commit()
        return new_offset
