"""FR-11 forecast audit: record when the predicted cutover end crosses the slip threshold.

The agent checks the forecast every loop. When the cutover slip first reaches
FORECAST_SLIP_THRESHOLD_MIN it writes ONE `forecast_slip_detected` event (numbers,
critical path, the overdue critical tasks behind it); when it drops back below, ONE
`forecast_slip_cleared` event. The last state lives in app_state, so a restart or
a second loop never writes the same alert twice.

WHY no email here: emails stay with the follow-up ladder (one per task, step and
episode), which already escalates every overdue task up to Leadership with the
forecast attached. This module only makes the schedule risk visible in the audit
trail and the logs. It is not an outbound action, so it also runs while paused.
"""

from __future__ import annotations

import json
import logging

from sqlalchemy import Engine
from sqlalchemy.orm import Session

from cutover.clock import Clock
from cutover.config import Settings
from cutover.db import get_state, record_event, set_state, to_naive_utc
from cutover.engine.forecast import CutoverForecast
from cutover.engine.task_repo import compute_forecast

log = logging.getLogger("cutover.forecast")
STATE_KEY = "forecast_slip_alerted"
AGENT = "agent"


def _summary(fc: CutoverForecast) -> dict:
    drivers = [tid for tid, f in fc.tasks.items() if f.critical and f.overdue]
    return {"slip_min": fc.slip_min, "planned_end": fc.planned_end, "forecast_end": fc.forecast_end,
            "at_least": fc.lower_bound, "critical_path": list(fc.critical_path),
            "overdue_critical_tasks": sorted(drivers), "at_risk": list(fc.at_risk),
            "cannot_forecast": len(fc.cannot_forecast)}


def check_forecast(engine: Engine, settings: Settings, clock: Clock) -> str | None:
    """Write the threshold event if the state changed. Returns the event type or None."""
    now = clock.now()
    with Session(engine) as s, s.begin():
        fc = compute_forecast(s, now, settings)
        slipping = fc.available and fc.slip_min >= settings.forecast_slip_threshold_min
        raw = get_state(s, STATE_KEY)
        before = json.loads(raw) if raw else {"alerted": False}
        if slipping == bool(before.get("alerted")):
            return None
        event = "forecast_slip_detected" if slipping else "forecast_slip_cleared"
        after = {"alerted": slipping, **_summary(fc)}
        reason = (f"forecast cutover end slips {fc.slip_min} min (threshold "
                  f"{settings.forecast_slip_threshold_min} min)" if slipping
                  else "forecast slip back below the threshold" if fc.available
                  else "cutover end can no longer be forecast")
        record_event(s, actor=AGENT, event_type=event, sim_utc=to_naive_utc(now), entity_type="control",
                     entity_id="forecast", before=before, after=after, reason=reason)
        set_state(s, STATE_KEY, json.dumps({"alerted": slipping, "slip_min": fc.slip_min}))
    log.warning(event, extra={"fields": {"event": event, "slip_min": fc.slip_min,
                                         "critical_path": list(fc.critical_path)}})
    return event
