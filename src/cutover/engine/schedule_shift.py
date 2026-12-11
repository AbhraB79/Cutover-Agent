"""Production schedule shift (v0.28, step B1): move the cutover start AND every planned date of the plan in force.

WHY: in production the plan (the local file in force or the SharePoint plan) is the controlled, auditable source
of truth. When the Cutover Manager postpones or moves the cutover BEFORE it has started, the plan itself must move,
not only the database. After the cutover has started, no date may change (schedule_lock()).

Flow (the same shape as the Test lab shift, which stays as it is):
1. preview_schedule_shift() - read-only: resolves ONE delta (new start, or +/- N minutes), shifts an in-memory copy
   of the plan (adapters.plan_excel.shift_workbook_bytes: the Test lab's own cell logic), and reports tasks moved,
   first start / last end old -> new, undated tasks, unreadable dates, daylight-saving crossings, the lock.
2. request_schedule_shift() - the Cutover Manager writer: reason, typed SHIFT SCHEDULE, the DST acknowledgement
   when needed; enqueues a control request (kind shift_schedule). The UI never writes the plan itself.
3. the agent runs _handle_shift() in its tick (serialised with the plan watcher and the status write-back),
   re-checks EVERY rule (the row is untrusted input), and writes the plan through the guarded write path.

Arithmetic is absolute (UTC), exactly like the Test lab: every task keeps its real distance from the start; across
a daylight-saving change the wall-clock time moves by one hour, which the preview says and the request must
acknowledge. The delta is whole minutes.

Every writer calls require_cutover_manager() first (tests/test_admin_access.py CM_WRITERS). The chat never
imports this module (tests/test_ui_admin.py).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from cutover.adapters.plan_excel import ShiftOutcome, shift_workbook_bytes
from cutover.adapters.plan_fetch import SOURCE_SHAREPOINT, PlanLocationError, PlanSourceError
from cutover.clock import CLOCK_OFFSET_KEY, Clock
from cutover.config import Settings
from cutover.db import ControlRequest, Task, get_state, record_event, set_state, to_naive_utc, utcnow_naive
from cutover.engine import control_requests as cr
from cutover.engine.cm_access import CutoverManagerActor, require_cutover_manager
from cutover.engine.cutover_start import ORIGIN_SHIFT, effective_cutover_start, set_cutover_start
from cutover.engine.status import NOT_STARTED
from cutover.redact import safe_error

SHIFT_CONFIRM = "SHIFT SCHEDULE"
ALARM_CONFIRM = "CLEAR ALARM"
MIN_LEAD_MINUTES = 15  # a new start must be at least this far ahead (a constant: never an Admin / UI setting)
MAX_SHIFT_MINUTES = 366 * 24 * 60  # one year either way
REASON_MAX = 500
ALARM_KEY = "schedule_shift_alarm"
EVENT_SHIFTED = "plan_schedule_shifted"
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f​-‏‪-‮⁦-⁩]")


class ShiftRefused(ValueError):
    """A refusal shown to the Cutover Manager (UI side)."""


# --- THE lock ------------------------------------------------------------------------------------------------


def production_cutover_started(s: Session, settings: Settings) -> bool:
    """B2 HOOK (production-started flag). In B1 there is no explicit "Start production cutover" button, so this is
    always False. Step B2 adds the flag here; schedule_lock() already treats True as "locked"."""
    return False


@dataclass(frozen=True)
class ScheduleLock:
    locked: bool
    reasons: tuple[str, ...] = ()


def schedule_lock(s: Session, settings: Settings, clock: Clock, *, new_start: datetime | None = None,
                  ignore_request_id: int | None = None) -> ScheduleLock:
    """THE rule "is the schedule locked, and why" (every reason, not only the first). Used by the page, the request
    writer and the agent handler alike."""
    from cutover.engine.plan_location import source_status
    from cutover.engine.plan_watch import STATE_KEY as SEEN_KEY
    from cutover.engine.plan_writeback import external_change

    reasons: list[str] = []
    now = clock.now()
    if production_cutover_started(s, settings):
        reasons.append("the production cutover has started")
    start, _ = effective_cutover_start(s, settings)
    if start is not None and now >= start:
        reasons.append("the cutover start has been reached")
    started = s.scalar(select(func.count()).select_from(Task).where(
        Task.removed.is_(False), Task.status != NOT_STARTED)) or 0
    if started:
        reasons.append(f"{started} task(s) are no longer Not Started")
    if new_start is not None and new_start < now + timedelta(minutes=MIN_LEAD_MINUTES):
        reasons.append(f"the new cutover start must be at least {MIN_LEAD_MINUTES} minutes ahead")
    if float(get_state(s, CLOCK_OFFSET_KEY, "0") or 0):
        reasons.append("the simulated clock is offset (a schedule shift needs real time)")
    src = source_status(s, settings)
    if src.ok is None:
        reasons.append("the agent has not read the plan source yet")
    elif not src.ok:
        reasons.append("the plan source's last read is not ok")
    seen = _json(get_state(s, SEEN_KEY))
    if seen.get("result") == "failed":
        reasons.append("the last plan import failed")
    ext = external_change(s)
    if ext is not None and not ext.acknowledged:
        reasons.append("an external change of the plan is not acknowledged yet")
    if alarm(s) is not None:
        reasons.append("a schedule shift did not verify (alarm): resolve it first")
    queued = select(func.count()).select_from(ControlRequest).where(
        ControlRequest.kind == cr.SHIFT_SCHEDULE, ControlRequest.state.in_((cr.PENDING, cr.RUNNING)))
    if ignore_request_id is not None:
        queued = queued.where(ControlRequest.id != ignore_request_id)
    if s.scalar(queued):
        reasons.append("a schedule shift is already queued")
    return ScheduleLock(bool(reasons), tuple(reasons))


def _json(raw: str | None) -> dict:
    try:
        data = json.loads(raw or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


# --- the preview -------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class SchedulePreview:
    """Read-only answer to "what would this shift do". Task IDs and counts only, never cell text."""

    possible: bool
    reasons: tuple[str, ...]  # lock reasons + refusals (empty when possible)
    source_type: str = "local"
    label: str = ""
    sha256: str | None = None
    etag: str | None = None
    delta_minutes: int = 0
    ref_start: datetime | None = None  # the start the delta is measured from
    ref_source: str = ""
    new_start: datetime | None = None
    first_start: tuple[datetime | None, datetime | None] = (None, None)  # old, new
    last_end: tuple[datetime | None, datetime | None] = (None, None)
    tasks_shifted: int = 0
    date_cells: int = 0  # planned moments that move (a start or an end)
    undated: tuple[str, ...] = ()
    unreadable: tuple[str, ...] = ()
    dst_tasks: tuple[str, ...] = ()  # tasks with a moment whose UTC offset changes (wall clock moves 1 h)
    writeback_on: bool = False
    refusals: tuple[str, ...] = field(default_factory=tuple)

    @property
    def needs_dst_ack(self) -> bool:
        return bool(self.dst_tasks)


def resolve_delta(ref_start: datetime | None, *, new_start: datetime | None = None,
                  shift_minutes: int | None = None) -> timedelta:
    """ONE delta from either input (whole minutes, like the Test lab). ShiftRefused on bad input."""
    if (new_start is None) == (shift_minutes is None):
        raise ShiftRefused("give either a new cutover start or a shift in minutes")
    if new_start is not None:
        if new_start.tzinfo is None:
            raise ShiftRefused("the new cutover start needs a timezone")
        if ref_start is None:
            raise ShiftRefused("there is no cutover start to move from (set CUTOVER_START or use a dated plan)")
        minutes = round((new_start - ref_start).total_seconds() / 60)
    else:
        if isinstance(shift_minutes, bool) or not isinstance(shift_minutes, int):
            raise ShiftRefused("the shift must be a whole number of minutes")
        minutes = shift_minutes
    if minutes == 0:
        raise ShiftRefused("the shift is zero: nothing would move")
    if abs(minutes) > MAX_SHIFT_MINUTES:
        raise ShiftRefused("the shift is larger than one year")
    return timedelta(minutes=minutes)


def _read_plan(s: Session, settings: Settings, fetcher=None):  # noqa: ANN001, ANN202
    """(fetcher, FetchedPlan, bytes) of the plan in force."""
    from cutover.engine.plan_location import make_plan_fetcher

    fetcher = fetcher or make_plan_fetcher(settings, s)
    fetched = fetcher.fetch()
    data = fetched.content if fetched.content is not None else fetched.path.read_bytes()
    return fetcher, fetched, data


def _reference(s: Session, settings: Settings, current: ShiftOutcome) -> tuple[datetime | None, str]:
    """The start the delta is measured from: the effective cutover start, else the plan's first planned start."""
    eff, source = effective_cutover_start(s, settings)
    if eff is not None:
        return eff, source
    return _summary(current)[0][0], "the plan's first start"


def _summary(outcome: ShiftOutcome):  # noqa: ANN202
    starts = [m for m in outcome.moves if m.which == "start_date"]
    ends = [m for m in outcome.moves if m.which == "end_date"]
    first = min(starts, key=lambda m: m.old) if starts else None
    last = max(ends, key=lambda m: m.old) if ends else None
    dst = sorted({m.task_id for m in outcome.moves if m.old.utcoffset() != m.new.utcoffset()})
    return ((first.old, first.new) if first else (None, None), (last.old, last.new) if last else (None, None), dst)


def preview_schedule_shift(s: Session, cm: CutoverManagerActor, settings: Settings, clock: Clock, *,
                           new_start: datetime | None = None, shift_minutes: int | None = None,
                           fetcher=None) -> SchedulePreview:  # noqa: ANN001
    """Read-only: what the shift would do to the plan in force. Writes nothing (no row, no event)."""
    require_cutover_manager(cm, settings)
    from cutover.engine.plan_writeback import writeback_enabled

    try:
        fetcher, fetched, data = _read_plan(s, settings, fetcher)
        _, current = shift_workbook_bytes(data, timedelta(0), settings.tz)  # read pass: the plan's own dates
    except (PlanSourceError, PlanLocationError, FileNotFoundError) as exc:
        return SchedulePreview(False, (f"the plan cannot be read: {exc}",))
    except Exception as exc:  # noqa: BLE001 - unreadable / too large: report, change nothing
        return SchedulePreview(False, (f"the plan cannot be read: {safe_error(exc)}",))
    ref, ref_source = _reference(s, settings, current)
    try:
        delta = resolve_delta(ref, new_start=new_start, shift_minutes=shift_minutes)
        _, outcome = shift_workbook_bytes(data, delta, settings.tz)
    except ShiftRefused as exc:
        return SchedulePreview(False, (str(exc),), source_type=fetcher.source_type, label=fetched.label)
    first, last, dst = _summary(outcome)
    target = ref + delta if ref is not None else None
    lock = schedule_lock(s, settings, clock, new_start=target)
    refusals = list(_refusals(s, settings, fetcher.source_type, len(outcome.moves), data))
    if ref is None:
        refusals.append("there is no cutover start to move (set CUTOVER_START or use a dated plan)")
    return SchedulePreview(
        possible=not lock.locked and not refusals, reasons=lock.reasons + tuple(refusals),
        source_type=fetcher.source_type, label=fetched.label, sha256=fetched.sha256(), etag=fetched.stat.etag,
        delta_minutes=int(delta.total_seconds() // 60), ref_start=ref, ref_source=ref_source, new_start=target,
        first_start=first, last_end=last, tasks_shifted=outcome.result.rows_shifted, date_cells=len(outcome.moves),
        undated=tuple(outcome.undated), unreadable=tuple(outcome.result.skipped), dst_tasks=tuple(dst),
        writeback_on=writeback_enabled(s, settings), refusals=tuple(refusals))


def _refusals(s: Session, settings: Settings, source_type: str, date_cells: int, data: bytes) -> list[str]:
    """Refusals that are not locks: the write path is not available for this plan (v0.28 decisions 2 and 3)."""
    from cutover.engine.plan_writeback import writeback_enabled

    out: list[str] = []
    if source_type == SOURCE_SHAREPOINT and date_cells:
        if not writeback_enabled(s, settings):
            out.append("the SharePoint plan has dates and write-back is off: turn write-back on first")
        from cutover.adapters.plan_excel import upload_unsafe_parts

        parts = upload_unsafe_parts(data)
        if parts:
            out.append("the SharePoint plan contains " + ", ".join(parts) + ", which the upload would drop: "
                       "the schedule cannot be shifted by the agent")
    return out


# --- the Cutover Manager writers ----------------------------------------------------------------------------


def clean_reason(reason: str | None) -> str:
    text = (reason or "").strip()
    if not text:
        raise ShiftRefused("a reason is required")
    if len(text) > REASON_MAX:
        raise ShiftRefused(f"the reason is longer than {REASON_MAX} characters")
    if _CONTROL.search(text):
        raise ShiftRefused("the reason contains control characters")
    return text


def request_schedule_shift(engine: Engine, cm: CutoverManagerActor, settings: Settings, clock: Clock, *,
                           preview: SchedulePreview, reason: str, confirm: str,
                           dst_acknowledged: bool = False) -> int:
    """Queue the shift for the agent (one control request + its audit event). Everything is checked again here and
    by the agent; returns the request id."""
    require_cutover_manager(cm, settings)
    if (confirm or "").strip() != SHIFT_CONFIRM:
        raise ShiftRefused(f"type {SHIFT_CONFIRM} to confirm")
    text = clean_reason(reason)
    if not preview.possible:
        raise ShiftRefused("not possible: " + "; ".join(preview.reasons))
    if preview.needs_dst_ack and dst_acknowledged is not True:
        raise ShiftRefused("the shift crosses a daylight-saving change: acknowledge it first")
    with Session(engine) as s:
        lock = schedule_lock(s, settings, clock, new_start=preview.new_start)
    if lock.locked:
        raise ShiftRefused("locked: " + "; ".join(lock.reasons))
    params = {"confirm": SHIFT_CONFIRM, "reason": text, "delta_minutes": preview.delta_minutes,
              "new_start": preview.new_start.isoformat() if preview.new_start else None,
              "sha256": preview.sha256, "etag": preview.etag, "date_cells": preview.date_cells,
              "tasks": preview.tasks_shifted, "dst_tasks": len(preview.dst_tasks),
              "dst_acknowledged": dst_acknowledged is True, "source_type": preview.source_type}
    return cr.enqueue(engine, kind=cr.SHIFT_SCHEDULE, params=params, requested_by=cm.audit_actor, clock=clock)


# --- the blocking alarm ----------------------------------------------------------------------------------------


def alarm(s: Session) -> dict | None:
    data = _json(get_state(s, ALARM_KEY))
    return data or None


def raise_alarm(s: Session, clock: Clock, *, why: str, details: dict, actor: str) -> None:
    """A shift whose result could not be verified: further shifts are refused until the Cutover Manager resolves
    it. Counts and hashes only (caller commits)."""
    set_state(s, ALARM_KEY, json.dumps({"why": why, "at": utcnow_naive().isoformat(), **details}))
    record_event(s, actor=actor, event_type="schedule_shift_alarm", sim_utc=to_naive_utc(clock.now()),
                 entity_type="plan", entity_id=str(details.get("label") or ""), after=details,
                 reason=f"schedule shift not verified: {why}")


def resolve_alarm(engine: Engine, cm: CutoverManagerActor, settings: Settings, clock: Clock, *, confirm: str,
                  reason: str) -> bool:
    """The Cutover Manager has checked the plan and clears the alarm (typed CLEAR ALARM + reason). Audited.
    Returns False when there was no alarm."""
    require_cutover_manager(cm, settings)
    if (confirm or "").strip() != ALARM_CONFIRM:
        raise ShiftRefused(f"type {ALARM_CONFIRM} to clear the alarm")
    text = clean_reason(reason)
    with Session(engine) as s, s.begin():
        before = alarm(s)
        if before is None:
            return False
        set_state(s, ALARM_KEY, "")
        record_event(s, actor=cm.audit_actor, event_type="schedule_shift_alarm_resolved",
                     sim_utc=to_naive_utc(clock.now()), entity_type="plan", entity_id=str(before.get("label") or ""),
                     before={"why": before.get("why")}, after={"resolved": True}, reason=text)
    return True


# --- the agent's handler ---------------------------------------------------------------------------------------


def _params(req: ControlRequest) -> dict:
    params = _json(req.params_json)
    if params.get("confirm") != SHIFT_CONFIRM:
        raise cr.Refused(f"confirmation missing: type {SHIFT_CONFIRM}")
    try:
        params["reason"] = clean_reason(params.get("reason"))
    except ShiftRefused as exc:
        raise cr.Refused(str(exc)) from None
    minutes = params.get("delta_minutes")
    if isinstance(minutes, bool) or not isinstance(minutes, int) or minutes == 0 or abs(minutes) > MAX_SHIFT_MINUTES:
        raise cr.Refused("the shift is missing or out of range")
    if not params.get("sha256"):
        raise cr.Refused("the preview is missing; preview the shift first")
    return params


def _handle_shift(engine: Engine, settings: Settings, clock: Clock, req: ControlRequest) -> dict:
    """Agent side: re-check every rule, then move the plan (if it has dates) and the cutover start together."""
    params = _params(req)
    delta = timedelta(minutes=params["delta_minutes"])
    with Session(engine) as s:
        try:
            fetcher, fetched, data = _read_plan(s, settings)
        except (PlanSourceError, PlanLocationError, FileNotFoundError) as exc:
            raise cr.Refused(f"nothing changed: the plan cannot be read ({exc})") from None
        if fetched.sha256() != params["sha256"]:
            raise cr.Refused("the plan changed since the preview; preview again")
        shifted, outcome = shift_workbook_bytes(data, delta, settings.tz)
        _, _, dst = _summary(outcome)
        ref, _ = _reference(s, settings, shift_workbook_bytes(data, timedelta(0), settings.tz)[1])
        if ref is None:
            raise cr.Refused("there is no cutover start to move")
        new_start = ref + delta
        lock = schedule_lock(s, settings, clock, new_start=new_start, ignore_request_id=req.id)
        if lock.locked:
            raise cr.Refused("locked: " + "; ".join(lock.reasons))
        refusals = _refusals(s, settings, fetcher.source_type, len(outcome.moves), data)
        if refusals:
            raise cr.Refused("; ".join(refusals))
        if len(outcome.moves) != params.get("date_cells"):
            raise cr.Refused("the plan changed since the preview; preview again")
        if dst and params.get("dst_acknowledged") is not True:
            raise cr.Refused("the shift crosses a daylight-saving change and was not acknowledged")
    ctx = {"req": req, "params": params, "delta": delta, "ref": ref, "new_start": new_start, "fetcher": fetcher,
           "fetched": fetched, "data": data, "shifted": shifted, "outcome": outcome}
    written = _write_plan(engine, settings, clock, ctx) if outcome.moves else {}
    return _finish(engine, settings, clock, ctx, written)


def _write_plan(engine: Engine, settings: Settings, clock: Clock, ctx: dict) -> dict:
    """Write the shifted dates to the plan in force (local file or SharePoint), verify, import. Commit (b)."""
    raise cr.Refused("writing planned dates is not available in this agent version")


def _finish(engine: Engine, settings: Settings, clock: Clock, ctx: dict, written: dict) -> dict:
    """Move the cutover start by the same delta and write THE audit event (one transaction)."""
    req, params, outcome, fetched = ctx["req"], ctx["params"], ctx["outcome"], ctx["fetched"]
    agent = f"agent (requested by {req.requested_by})"
    with Session(engine) as s, s.begin():
        before, after = set_cutover_start(s, settings, ctx["new_start"], actor=agent,
                                          sim_utc=to_naive_utc(clock.now()),
                                          reason="Production Cutover: schedule shift",
                                          details={"schedule_shift_request": req.id}, origin=ORIGIN_SHIFT)
        details = {"old_start": before[0], "new_start": after[0], "delta_minutes": params["delta_minutes"],
                   "tasks_shifted": outcome.result.rows_shifted, "date_cells": len(outcome.moves),
                   "skipped": outcome.result.skipped, "undated": len(outcome.undated),
                   "dst_tasks": params.get("dst_tasks", 0), "source_type": ctx["fetcher"].source_type,
                   "sha256_before": fetched.sha256(), "sha256_after": written.get("sha256_after", fetched.sha256()),
                   "etag_before": fetched.stat.etag, "etag_after": written.get("etag_after"),
                   "write_mode": written.get("mode", "none (no date cells)"), "request_id": req.id,
                   "executed_by": "agent"}
        record_event(s, actor=req.requested_by, event_type=EVENT_SHIFTED, sim_utc=to_naive_utc(clock.now()),
                     entity_type="plan", entity_id=fetched.label, before={"cutover_start": before[0]},
                     after=details, reason=params["reason"])
    return {k: v for k, v in details.items() if k not in ("skipped",)} | {"skipped": len(outcome.result.skipped)}


cr_handlers = {cr.SHIFT_SCHEDULE: _handle_shift}
