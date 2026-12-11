"""The effective cutover start time (Phase 11 Test lab).

The plan has no start/end dates, so the FR-11 forecast, derived planned ends and overdue
detection are anchored by a cutover start. It comes from, in this order:
  1. a runtime setting in the DB (app_state 'cutover_start_override'), set from the Test lab
     by the agent (a control request) and audited ('cutover_start_set');
  2. the CUTOVER_START environment variable;
  3. nothing: "cannot forecast" (as before).
v0.28: the Production Cutover schedule shift moves the same runtime setting (together with the plan's dates)
and marks it (ORIGIN_KEY) so the source reads SOURCE_SHIFT; display only, the value rules are unchanged.
WHY a DB setting: a rehearsal needs "start in 10 minutes" without editing .env and restarting
both containers. Engine code must read the start through effective_cutover_start(), never
settings.cutover_start_at directly, so the agent and the UI always agree.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy.orm import Session

from cutover.config import Settings
from cutover.db import get_state, record_event, set_state

OVERRIDE_KEY = "cutover_start_override"
SOURCE_LAB = "Test lab (runtime setting)"
SOURCE_ENV = "CUTOVER_START (environment)"
SOURCE_NONE = "not set"
SOURCE_SHIFT = "Production Cutover (schedule shift)"  # v0.28 label only
ORIGIN_KEY = "cutover_start_origin"  # v0.28: "schedule_shift" when the last setter was the production shift
ORIGIN_SHIFT = "schedule_shift"


def effective_cutover_start(s: Session, settings: Settings) -> tuple[datetime | None, str]:
    """(start as an aware datetime in TIMEZONE, or None; where it came from)."""
    raw = get_state(s, OVERRIDE_KEY) or ""
    if raw:
        source = SOURCE_SHIFT if get_state(s, ORIGIN_KEY) == ORIGIN_SHIFT else SOURCE_LAB
        return datetime.fromisoformat(raw).astimezone(settings.tz), source
    if settings.cutover_start_at is not None:
        return settings.cutover_start_at, SOURCE_ENV
    return None, SOURCE_NONE


def set_cutover_start(s: Session, settings: Settings, value: datetime | None, *, actor: str, sim_utc: datetime,
                      reason: str, details: dict | None = None, origin: str | None = None,
                      ) -> tuple[tuple[datetime | None, str], tuple[datetime | None, str]]:
    """Set (or with None: clear) the runtime cutover start, with one audit event. Caller commits.
    details (e.g. a planned-date shift) are added to that one event. Returns ((before, source), (after, source)).
    origin (v0.28): ORIGIN_SHIFT from the production schedule shift (label only); any other setter clears it."""
    if value is not None and value.tzinfo is None:
        raise ValueError("the cutover start must be timezone-aware")
    before = effective_cutover_start(s, settings)
    set_state(s, OVERRIDE_KEY, "" if value is None else value.astimezone(UTC).isoformat())
    if origin or get_state(s, ORIGIN_KEY):  # never creates the key for the Test lab: app_state stays as before
        set_state(s, ORIGIN_KEY, origin or "")
    s.flush()
    after = effective_cutover_start(s, settings)
    record_event(s, actor=actor, event_type="cutover_start_set", sim_utc=sim_utc, entity_type="control",
                 entity_id=OVERRIDE_KEY, before={"value": before[0], "source": before[1]},
                 after={"value": after[0], "source": after[1], **(details or {})}, reason=reason)
    return before, after
