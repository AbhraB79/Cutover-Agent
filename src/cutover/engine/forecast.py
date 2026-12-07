"""FR-11 schedule forecast: when will the cutover finish, and which tasks drive the end?

Pure and deterministic (no DB, no clock reads): the caller passes `now`, so the agent
loop, the dashboard, the chatbot and the tests all get the same answer, and time
travel is just a different `now`. The LLM never computes any of this.

Method (critical-path method, calendar time, unlimited resources):

1. Baseline pass (the plan, ignoring actuals and `now`), in dependency order:
       B_start = max(planned start, latest B_end of the predecessors)
                 (a task with neither uses CUTOVER_START, if it is set)
       B_end   = planned end if the plan gives one, else B_start + duration
   A baseline the plan did not give directly is marked "derived".

2. Forecast pass, in dependency order, by status:
       Completed        F_end = actual end (missing: min(B_end, now), noted)
       In Progress      F_end = max(actual start + duration, now + MIN_REMAINING)
                        (no actual start: max(B_end, now + MIN_REMAINING), lower bound)
       Blocked/On Hold  F_end = max(B_end, now + MIN_REMAINING), lower bound: before its
                        planned end it adds no delay; after that every minute it stays
                        open is delay (the Cutover Manager's rule)
       Not started /    F_start = max(planned start (or CUTOVER_START for a root),
       Ready                      latest predecessor F_end, now)
                        F_end   = F_start + duration
                        (a start DERIVED from predecessors never holds work back, so a
                        task finished early pulls its successors in)
   A "lower bound" spreads to successors: their finish is "at least" this time.

3. Slip = F_end - B_end. Cutover planned end = max B_end, forecast end = max F_end.

4. Critical (driving) path: walk back from the task(s) that finish last, through the
   predecessor(s) whose forecast finish set the successor's start. Started tasks end
   the walk (nothing upstream can delay them any more).

5. Auto summary tasks (Phase 12) have no work of their own, so nothing is counted twice:
       span = earliest child start .. latest child finish (a planned date given in the plan
       is kept as its baseline); Completed = its actual end. It is ordered after its children,
       is never overdue or "at risk" itself, and the driving path passes through it to the
       child that sets its finish. If a child cannot be forecast, neither can the summary.

WHY "cannot forecast" instead of a guess (golden rule 2): a task with no duration, a
quarantined task (unknown predecessor / cycle), an unknown status, or a root task with
no planned start and no CUTOVER_START gets a reason, and so does everything downstream
of it. The cutover forecast is then marked partial; it never silently drops tasks.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from cutover.engine.status import BLOCKED, COMPLETED, IN_PROGRESS, NOT_STARTED, ON_HOLD_MANAGER, canonical

ASSUMPTIONS = (
    "Durations are calendar time (DAY_HOURS per day); there is no working-hours calendar.",
    "Resources are unlimited: a task starts as soon as its predecessors finish.",
    "Open work never needs less than FORECAST_MIN_REMAINING_MIN more minutes.",
    "Blocked / On Hold tasks are lower bounds: after their planned end, every minute open is delay.",
)


@dataclass(frozen=True)
class ForecastInput:
    """What the forecast needs about one task (datetimes timezone-aware)."""

    task_id: str
    name: str = ""
    status: str = NOT_STARTED
    predecessors: tuple[str, ...] = ()
    duration_min: int | None = None
    planned_start: datetime | None = None
    planned_end: datetime | None = None
    actual_start: datetime | None = None
    actual_end: datetime | None = None
    critical_flag: bool = False  # Critical (Y/N) column of the plan
    quarantined: bool = False
    quarantine_reason: str | None = None
    sheet_row: int = 0
    auto_summary: bool = False  # Phase 12: span of its children, no duration of its own
    children: tuple[str, ...] = ()
    extra_delay_min: int = 0  # Phase 12 what-if only: this open task finishes that much later


@dataclass(frozen=True)
class TaskForecast:
    task_id: str
    name: str
    status: str
    cannot_forecast: str | None = None  # reason; all other fields may be None then
    baseline_start: datetime | None = None
    baseline_end: datetime | None = None
    baseline_derived: bool = False
    forecast_start: datetime | None = None
    forecast_end: datetime | None = None
    lower_bound: bool = False
    slip_min: int | None = None
    overdue: bool = False
    on_critical_path: bool = False
    critical: bool = False  # plan flag or on the driving path
    at_risk: bool = False
    note: str = ""
    sheet_row: int = 0


@dataclass(frozen=True)
class CutoverForecast:
    now: datetime
    tasks: dict[str, TaskForecast]
    planned_end: datetime | None = None
    forecast_end: datetime | None = None
    slip_min: int | None = None
    lower_bound: bool = False
    critical_path: tuple[str, ...] = ()  # start -> end
    at_risk: tuple[str, ...] = ()
    cannot_forecast: tuple[tuple[str, str], ...] = ()  # (task_id, reason), plan order
    assumptions: tuple[str, ...] = ASSUMPTIONS

    @property
    def partial(self) -> bool:
        return bool(self.cannot_forecast)

    @property
    def available(self) -> bool:
        return self.forecast_end is not None


@dataclass
class _Work:
    """Mutable per-task scratch values while the passes run."""

    t: ForecastInput
    duration: timedelta | None = None
    reason: str | None = None
    b_start: datetime | None = None
    b_end: datetime | None = None
    derived: bool = False
    f_start: datetime | None = None
    f_end: datetime | None = None
    lower: bool = False
    started: bool = False  # forecast start is a fact, not driven by predecessors
    anchor: datetime | None = None  # explicit planned start, or CUTOVER_START for a root task
    notes: list[str] = field(default_factory=list)


def _minutes(delta: timedelta) -> int:
    """Whole minutes, rounded toward zero, so tiny float noise never shows as 1 min slip."""
    return int(delta.total_seconds() // 60) if delta >= timedelta(0) else -int(-delta.total_seconds() // 60)


def _order(tasks: dict[str, ForecastInput]) -> tuple[list[str], set[str]]:
    """Kahn topological order (ties in plan order). Returns (order, ids left in a cycle)."""
    indeg = {tid: 0 for tid in tasks}
    succs: dict[str, list[str]] = {tid: [] for tid in tasks}
    for tid, t in tasks.items():
        for p in set(_upstream(t)):
            if p in tasks:
                indeg[tid] += 1
                succs[p].append(tid)
    key = lambda tid: (tasks[tid].sheet_row, tid)  # noqa: E731
    ready = sorted((tid for tid, d in indeg.items() if d == 0), key=key)
    order: list[str] = []
    while ready:
        tid = ready.pop(0)
        order.append(tid)
        for s in succs[tid]:
            indeg[s] -= 1
            if indeg[s] == 0:
                ready.append(s)
        ready.sort(key=key)
    return order, set(tasks) - set(order)


def _upstream(t: ForecastInput) -> tuple[str, ...]:
    """What must be computed before t: its predecessors, and for an Auto summary its children."""
    return t.predecessors + t.children if t.auto_summary else t.predecessors


def _own_reason(t: ForecastInput, known: set[str]) -> str | None:
    if t.quarantined:
        return f"quarantined: {t.quarantine_reason or 'plan problem'}"
    if canonical(t.status) is None:
        return f"unknown status '{t.status}'"
    missing = [p for p in t.predecessors if p not in known]
    if missing:
        return f"unknown predecessor {', '.join(missing)}"
    if t.auto_summary:
        return None if t.children else "Auto summary task without children"
    if t.duration_min is None and not (t.planned_start and t.planned_end):
        return "no duration in the plan"
    return None


def _baseline(w: _Work, preds: list[_Work], cutover_start: datetime | None) -> None:
    t = w.t
    starts = [p.b_end for p in preds] + ([t.planned_start] if t.planned_start else [])
    if not starts:
        if cutover_start is None:
            w.reason = "no planned start, no predecessors and CUTOVER_START is not set"
            return
        starts = [cutover_start]
    w.anchor = t.planned_start or (cutover_start if not preds else None)
    w.b_start = max(starts)
    w.b_end = t.planned_end if t.planned_end is not None else w.b_start + w.duration
    w.derived = t.planned_start is None or t.planned_end is None


def _summary(w: _Work, kids: list[_Work], now: datetime) -> None:
    """Auto summary task: baseline and forecast are the span of its children (no own duration)."""
    t = w.t
    w.b_start = t.planned_start or min(k.b_start for k in kids)
    w.b_end = t.planned_end or max(k.b_end for k in kids)
    w.derived = t.planned_start is None or t.planned_end is None
    w.f_start = min(k.f_start for k in kids)
    if canonical(t.status) == COMPLETED:
        w.f_end = t.actual_end or max(k.f_end for k in kids)
    else:
        w.f_end = max(k.f_end for k in kids)
        w.lower = any(k.lower for k in kids if k.f_end == w.f_end)
    w.started = False  # the driving-path walk always continues into the driving child


def _forecast(w: _Work, preds: list[_Work], now: datetime, min_remaining: timedelta) -> None:
    t, status = w.t, canonical(w.t.status)
    floor = now + min_remaining
    if status == COMPLETED:
        w.started = True
        if t.actual_end is not None:
            w.f_end = t.actual_end
        else:
            w.f_end = min(w.b_end, now)
            w.notes.append("completed without an actual end time: planned end used")
        w.f_start = t.actual_start or min(w.b_start, w.f_end)
    elif status == IN_PROGRESS:
        w.started = True
        if t.actual_start is not None:
            w.f_start = t.actual_start
            w.f_end = max(t.actual_start + w.duration, floor)
            if w.f_end == floor and floor > t.actual_start + w.duration:
                w.notes.append("running longer than planned")
        else:
            w.f_start = w.b_start
            w.f_end = max(w.b_end, floor)
            w.lower = True
            w.notes.append("actual start unknown: lower bound")
    elif status in (BLOCKED, ON_HOLD_MANAGER):
        w.started = True
        w.f_start = w.b_start
        w.f_end = max(w.b_end, floor)
        w.lower = True
        w.notes.append(f"{status.lower()}: still open, lower bound")
    else:  # Not Started / Ready - Notified
        # only a real start constraint holds work back, not a start derived from predecessors
        starts = [now] + ([w.anchor] if w.anchor else []) + [p.f_end for p in preds]
        w.f_start = max(starts)
        w.f_end = w.f_start + w.duration
    if t.extra_delay_min and status != COMPLETED:  # what-if: an in-memory copy, never the DB
        w.f_end += timedelta(minutes=t.extra_delay_min)
        w.notes.append(f"what-if: +{t.extra_delay_min} min")
    if any(p.lower for p in preds) and status not in (COMPLETED,):
        if not w.lower:
            w.notes.append("upstream is a lower bound")
        w.lower = True


def _driving_path(works: dict[str, _Work], order: list[str]) -> tuple[set[str], tuple[str, ...]]:
    """Tasks on the driving path(s) to the forecast end, and one ordered chain for display."""
    done = [works[tid] for tid in order if works[tid].reason is None]
    if not done:
        return set(), ()
    end = max(w.f_end for w in done)
    ends = [w for w in done if w.f_end == end]
    on: set[str] = set()
    stack = [w.t.task_id for w in ends]
    while stack:
        tid = stack.pop()
        if tid in on:
            continue
        on.add(tid)
        w = works[tid]
        if w.t.auto_summary:
            stack.extend(c for c in w.t.children if works[c].f_end == w.f_end)
            continue
        if w.started:
            continue
        for p in w.t.predecessors:
            pw = works[p]
            if pw.f_end == w.f_start:
                stack.append(p)
    # one readable chain: from the first end task (plan order) back through the latest driver
    chain: list[str] = []
    real_ends = [w for w in ends if not w.t.auto_summary] or ends
    cur: _Work | None = min(real_ends, key=lambda w: (w.t.sheet_row, w.t.task_id))
    while cur is not None:
        if cur.t.auto_summary:  # pass through to the child that sets its finish; not listed itself
            drivers = [works[c] for c in cur.t.children if works[c].f_end == cur.f_end]
            cur = min(drivers, key=lambda w: (w.t.sheet_row, w.t.task_id)) if drivers else None
            continue
        chain.append(cur.t.task_id)
        if cur.started:
            break
        drivers = [works[p] for p in cur.t.predecessors if works[p].f_end == cur.f_start]
        cur = min(drivers, key=lambda w: (w.t.sheet_row, w.t.task_id)) if drivers else None
    return on, tuple(reversed(chain))


def forecast(
    inputs: Iterable[ForecastInput],
    now: datetime,
    *,
    cutover_start: datetime | None = None,
    min_remaining_min: int = 15,
    slip_threshold_min: int = 30,
) -> CutoverForecast:
    """The whole-cutover forecast at `now` (see the module docstring for the method)."""
    tasks = {t.task_id: t for t in inputs}
    order, cyclic = _order(tasks)
    known = set(tasks)
    works: dict[str, _Work] = {tid: _Work(t) for tid, t in tasks.items()}
    min_remaining = timedelta(minutes=min_remaining_min)

    for tid in cyclic:
        works[tid].reason = "dependency cycle"
    for tid in order:
        w = works[tid]
        w.reason = _own_reason(w.t, known)
        if w.reason is None:
            bad = [p for p in _upstream(w.t) if works[p].reason is not None]
            if bad:
                w.reason = f"upstream cannot be forecast ({', '.join(bad)})"
        if w.reason is not None:
            continue
        t = w.t
        if t.auto_summary:
            _summary(w, [works[c] for c in t.children], now)
            continue
        w.duration = (timedelta(minutes=t.duration_min) if t.duration_min is not None
                      else t.planned_end - t.planned_start)
        preds = [works[p] for p in t.predecessors]
        _baseline(w, preds, cutover_start)
        if w.reason is None:
            _forecast(w, preds, now, min_remaining)

    on_path, chain = _driving_path(works, order)
    out: dict[str, TaskForecast] = {}
    for tid in order + sorted(cyclic, key=lambda x: (tasks[x].sheet_row, x)):
        w, t = works[tid], works[tid].t
        if w.reason is not None:
            out[tid] = TaskForecast(tid, t.name, t.status, cannot_forecast=w.reason, critical=t.critical_flag,
                                    sheet_row=t.sheet_row)
            continue
        status = canonical(t.status)
        slip = _minutes(w.f_end - w.b_end)
        overdue = status != COMPLETED and now > w.b_end and not t.auto_summary
        critical = t.critical_flag or tid in on_path
        at_risk = not t.auto_summary and ((status != COMPLETED and slip >= slip_threshold_min)
                                          or (critical and overdue))
        out[tid] = TaskForecast(
            tid, t.name, t.status, baseline_start=w.b_start, baseline_end=w.b_end, baseline_derived=w.derived,
            forecast_start=w.f_start, forecast_end=w.f_end, lower_bound=w.lower, slip_min=slip, overdue=overdue,
            on_critical_path=tid in on_path, critical=critical, at_risk=at_risk, note="; ".join(w.notes),
            sheet_row=t.sheet_row)

    plan_order = sorted(out.values(), key=lambda f: (f.sheet_row, f.task_id))
    ok = [f for f in plan_order if f.cannot_forecast is None]
    cannot = tuple((f.task_id, f.cannot_forecast) for f in plan_order if f.cannot_forecast is not None)
    if not ok:
        return CutoverForecast(now=now, tasks=out, cannot_forecast=cannot)
    planned_end = max(f.baseline_end for f in ok)
    forecast_end = max(f.forecast_end for f in ok)
    lower = any(f.lower_bound for f in ok if f.forecast_end == forecast_end)
    return CutoverForecast(
        now=now, tasks=out, planned_end=planned_end, forecast_end=forecast_end,
        slip_min=_minutes(forecast_end - planned_end), lower_bound=lower, critical_path=chain,
        at_risk=tuple(f.task_id for f in ok if f.at_risk), cannot_forecast=cannot)


def baseline_ends(inputs: Iterable[ForecastInput], cutover_start: datetime | None) -> dict[str, datetime]:
    """Planned end per task: from the plan, or derived from CUTOVER_START + durations.

    The baseline pass does not depend on `now`, so any value works; tasks that cannot be
    forecast are left out. Used so overdue detection and the follow-up ladder also work
    for an undated plan once CUTOVER_START anchors it.
    """
    anchor = cutover_start or datetime(2000, 1, 1, tzinfo=UTC)
    fc = forecast(inputs, anchor, cutover_start=cutover_start)
    return {tid: f.baseline_end for tid, f in fc.tasks.items() if f.baseline_end is not None}
