"""Phase 12 delay what-if (FR-11), Cutover Manager only: "if task X finishes N minutes later,
what happens to the cutover end?"

Pure and read-only: the FR-11 forecast runs twice on in-memory ForecastInputs, once as is
and once with ForecastInput.extra_delay_min on the chosen task. Nothing is written to the
database, no email or chat is sent, and no LLM is involved (golden rule 1).

Reported: current and delayed predicted end, the extra delay on the cutover end (0 when the
task's slack absorbs it), whether the task is on the current critical path, the tasks the
delay pushes past their planned end, and the new critical path. Missing schedule data is
reported as "cannot forecast" with the reason, never guessed.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import datetime

from sqlalchemy import Engine
from sqlalchemy.orm import Session

from cutover.config import Settings
from cutover.engine.access import AccessError, Principal, Role
from cutover.engine.cutover_start import effective_cutover_start
from cutover.engine.forecast import ForecastInput, forecast
from cutover.engine.status import COMPLETED, canonical

MAX_DELAY_MIN = 7 * 24 * 60  # a week: anything larger is a re-plan, not a what-if


@dataclass(frozen=True)
class PushedTask:
    task_id: str
    name: str
    planned_end: datetime
    forecast_end: datetime  # with the delay
    late_min: int  # past its planned end, with the delay


@dataclass(frozen=True)
class WhatIfResult:
    task_id: str
    name: str
    delay_min: int
    cannot_forecast: str | None = None  # reason; the other fields are then empty
    current_end: datetime | None = None
    new_end: datetime | None = None
    extra_end_min: int = 0  # how much later the cutover ends (0 = absorbed by slack)
    absorbed_min: int = 0  # the part of the delay the schedule absorbs
    on_critical_path: bool = False  # the task is on the CURRENT critical path
    lower_bound: bool = False  # predicted ends are "at least" (blocked / open work upstream)
    pushed_late: tuple[PushedTask, ...] = ()  # newly past their planned end because of the delay
    new_critical_path: tuple[str, ...] = ()
    partial: int = 0  # tasks elsewhere in the plan that cannot be forecast


def _minutes(a: datetime, b: datetime) -> int:
    return int((a - b).total_seconds() // 60)


def what_if(principal: Principal, inputs: Iterable[ForecastInput], now: datetime, task_id: str, delay_min: int,
            *, cutover_start: datetime | None, min_remaining_min: int = 15) -> WhatIfResult:
    """The what-if for one task and delay. AccessError for anyone but the Cutover Manager."""
    if principal.role != Role.CUTOVER_MANAGER:
        raise AccessError("the delay what-if is for the Cutover Manager only")
    if not 0 < int(delay_min) <= MAX_DELAY_MIN:
        raise ValueError(f"delay must be between 1 and {MAX_DELAY_MIN} minutes")
    tasks = {t.task_id: t for t in inputs}
    if task_id not in tasks:
        raise KeyError(task_id)
    t = tasks[task_id]

    def cannot(reason: str, partial: int = 0) -> WhatIfResult:
        return WhatIfResult(task_id, t.name, delay_min, cannot_forecast=reason, partial=partial)

    if canonical(t.status) == COMPLETED:
        return cannot("the task is already Completed: a delay cannot apply")
    if t.auto_summary:
        return cannot("an Auto summary task has no work of its own: delay one of its child tasks")

    base = forecast(tasks.values(), now, cutover_start=cutover_start, min_remaining_min=min_remaining_min)
    if not base.available:
        return cannot("the cutover end cannot be forecast (set CUTOVER_START or plan dates)", len(base.cannot_forecast))
    own = base.tasks[task_id]
    if own.cannot_forecast:
        return cannot(own.cannot_forecast, len(base.cannot_forecast))

    delayed = [replace(x, extra_delay_min=delay_min) if x.task_id == task_id else x for x in tasks.values()]
    new = forecast(delayed, now, cutover_start=cutover_start, min_remaining_min=min_remaining_min)
    extra = max(0, _minutes(new.forecast_end, base.forecast_end))
    pushed = []
    for tid, nf in new.tasks.items():
        of = base.tasks[tid]
        if nf.cannot_forecast or tasks[tid].auto_summary or canonical(nf.status) == COMPLETED:
            continue
        if nf.forecast_end > nf.baseline_end >= of.forecast_end:  # on time before, late now
            pushed.append(PushedTask(tid, nf.name, nf.baseline_end, nf.forecast_end,
                                     _minutes(nf.forecast_end, nf.baseline_end)))
    pushed.sort(key=lambda p: (-p.late_min, p.task_id))
    return WhatIfResult(
        task_id, t.name, delay_min, current_end=base.forecast_end, new_end=new.forecast_end,
        extra_end_min=extra, absorbed_min=max(0, delay_min - extra), on_critical_path=own.on_critical_path,
        lower_bound=new.lower_bound, pushed_late=tuple(pushed), new_critical_path=new.critical_path,
        partial=len(new.cannot_forecast))


# --- DB glue (read-only) ------------------------------------------------------------------------


def candidates(inputs: Iterable[ForecastInput]) -> list[tuple[str, str]]:
    """(task_id, name) of tasks a delay can apply to: open and real work, plan order."""
    return [(t.task_id, t.name) for t in sorted(inputs, key=lambda t: (t.sheet_row, t.task_id))
            if not t.auto_summary and canonical(t.status) != COMPLETED]


def load_inputs(ro_engine: Engine, settings: Settings, now: datetime) -> tuple[list[ForecastInput], datetime | None]:
    """Forecast inputs + effective cutover start, through a read-only connection."""
    from cutover.engine.task_repo import load_forecast_inputs

    with Session(ro_engine) as s:
        return load_forecast_inputs(s, now.tzinfo or settings.tz, settings), effective_cutover_start(s, settings)[0]


def run_what_if(principal: Principal, ro_engine: Engine, settings: Settings, now: datetime, task_id: str,
                delay_min: int) -> WhatIfResult:
    if principal.role != Role.CUTOVER_MANAGER:  # checked before anything is read
        raise AccessError("the delay what-if is for the Cutover Manager only")
    inputs, start = load_inputs(ro_engine, settings, now)
    return what_if(principal, inputs, now, task_id, delay_min, cutover_start=start,
                   min_remaining_min=settings.forecast_min_remaining_min)
