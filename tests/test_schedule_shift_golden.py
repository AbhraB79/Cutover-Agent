"""v0.28 golden snapshot (taken on v0.27 code BEFORE the schedule shift was built): what must NOT change.

Covers the existing behaviour the production schedule shift touches or sits next to:
- ExcelPlanSource.shift_dates (the Test lab's cell logic): every cell of the workbook after a shift, in IST and
  across a daylight-saving change in New York;
- the Test lab's "cutover start + shift planned dates" control request: DB planned dates, effective start, the
  cutover_start_set event, and the plan watcher NOT re-importing the agent's own shift;
- the status write-back's choice of cells (compute_changes over locate_task_cells) on a dated plan;
- plan_writeback.cutover_in_progress.

NEVER regenerate tests/fixtures/schedule_shift_golden.json to make this pass: a difference is a regression.
(It was written once with _write_golden() on the v0.27 baseline.)
"""

from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import openpyxl
from sqlalchemy import select
from sqlalchemy.orm import Session

from cutover.adapters.plan_excel import ExcelPlanSource, locate_task_cells
from cutover.db import Event, Task, init_db, make_engine
from cutover.engine import control_requests as cr
from cutover.engine.cutover_start import effective_cutover_start
from cutover.engine.plan_store import run_import
from cutover.engine.plan_watch import check_plan_file
from cutover.engine.plan_writeback import compute_changes, cutover_in_progress, desired_cells
from cutover.engine.task_repo import set_task_status
from cutover.engine.test_lab import HANDLERS, shift_preview
from plan_helpers import FixedClock, write_plan
from test_followup_runner import IST, at, settings as fu_settings
from test_shift_dates import task

GOLDEN = Path(__file__).parent / "fixtures" / "schedule_shift_golden.json"
NY = ZoneInfo("America/New_York")


def _v(value):  # noqa: ANN001, ANN202 - JSON-able, keeps the cell's kind visible
    if isinstance(value, datetime):
        return ["datetime", value.isoformat()]
    if isinstance(value, date):
        return ["date", value.isoformat()]
    if isinstance(value, time):
        return ["time", value.isoformat()]
    return value


def _dump(path: Path) -> dict:
    wb = openpyxl.load_workbook(path)
    try:
        return {ws.title: [[_v(c) for c in row] for row in ws.iter_rows(values_only=True)] for ws in wb.worksheets}
    finally:
        wb.close()


def _dated_plan(path: Path) -> Path:
    return write_plan(path, [
        task("A", **{"Start Date": datetime(2026, 12, 5), "Start Time": "08:00",
                     "End Date": datetime(2026, 12, 5), "End Time": "10:00"}),
        task("B", Predecessors="A", **{"Start Date": datetime(2026, 12, 5, 10, 30),
                                       "End Date": datetime(2026, 12, 5, 12, 0)}),
        task("C", **{"Start Date": "05.12.2026", "Start Time": time(8, 0)}),
        task("D"),
        {"Task Name": "SECTION 2", "Start Date": datetime(2026, 12, 1), "Start Time": "07:00"},
        task("E", **{"Start Date": "not a date", "Start Time": "08:00"}),
        task("F", **{"Start Date": datetime(2026, 3, 7), "Start Time": "08:00",
                     "End Date": datetime(2026, 3, 8), "End Time": "08:00"}),
    ])


def compute(tmp: Path) -> dict:
    out: dict = {}
    # 1. the adapter method
    for name, delta, tz in (("ist_plus_26h", timedelta(hours=26), IST), ("ny_plus_24h_dst", timedelta(hours=24), NY),
                            ("ist_minus_90m", timedelta(minutes=-90), IST)):
        plan = _dated_plan(tmp / f"{name}.xlsx")
        res = ExcelPlanSource(plan).shift_dates(delta, tz)
        out[f"shift_dates/{name}"] = {"rows_shifted": res.rows_shifted, "skipped": res.skipped, "cells": _dump(plan)}

    # 2. the Test lab control request (cutover start + shift)
    plan = _dated_plan(tmp / "lab.xlsx")
    settings = fu_settings(cutover_start="2026-12-05T08:00").model_copy(update={
        "database_url": f"sqlite:///{tmp / 'lab.sqlite'}", "plan_path": str(plan)})
    engine = make_engine(settings.database_url)
    init_db(engine)
    clock = FixedClock(at(7))
    run_import(engine, ExcelPlanSource(plan), settings, clock, actor="test")
    with Session(engine) as s:
        pv = shift_preview(s, settings, at(10))
        out["lab/in_progress_before"] = cutover_in_progress(s, settings, clock)
        dated = {t.task_id: (str(t.planned_start_utc), str(t.planned_end_utc)) for t in s.scalars(select(Task))}
    out["lab/planned_before"] = dated
    cr.enqueue(engine, kind=cr.SET_CUTOVER_START, requested_by="ui:Cutover Manager", clock=clock,
               params={"confirm": "START", "mode": "at", "at": at(10).isoformat(), "shift_dates": True,
                       "preview": {"delta_seconds": int(pv.delta.total_seconds()), "tasks": pv.dated_tasks}})
    cr.run_pending(engine, settings, clock, HANDLERS)
    view = cr.request_views(engine)[0]
    shift = dict(view.result.get("shift") or {})
    shift.pop("plan_backup", None)  # a timestamped file name
    out["lab/request"] = {"state": view.state, "shift": shift}
    with Session(engine) as s:
        out["lab/planned_after"] = {t.task_id: (str(t.planned_start_utc), str(t.planned_end_utc))
                                    for t in s.scalars(select(Task))}
        start, source = effective_cutover_start(s, settings)
        out["lab/effective_start"] = [start.isoformat(), source]
        ev = s.scalars(select(Event).where(Event.event_type == "cutover_start_set")).one()
        after = json.loads(ev.after_json)
        after.get("shift", {}).pop("plan_backup", None)
        out["lab/event"] = {"actor": ev.actor, "reason": ev.reason, "after": after}
    out["lab/cells"] = _dump(plan)
    future = (datetime.now() + timedelta(hours=1)).timestamp()
    out["lab/watcher_after_shift"] = check_plan_file(engine, settings, clock, path=plan, now_real=future)

    # 3. the status write-back's cell choice on a dated plan (dates in the DB differ from the file on purpose)
    with Session(engine) as s, s.begin():
        set_task_status(s, "A", "In Progress", "started", actor="test", clock=clock, settings=settings)
        s.get(Task, "B").planned_start_utc = datetime(2030, 1, 1)
    with Session(engine) as s:
        changes = compute_changes(locate_task_cells(plan), desired_cells(s))
        out["writeback/changes"] = sorted([c.task_id, c.key, c.address, _v(c.value)] for c in changes)
        out["lab/in_progress_after_start"] = cutover_in_progress(s, settings, clock)
    engine.dispose()
    return json.loads(json.dumps(out))  # tuples -> lists, exactly as stored


def _write_golden(tmp: Path) -> None:  # pragma: no cover - run once on the v0.27 baseline
    GOLDEN.write_text(json.dumps(compute(tmp), indent=1, sort_keys=True) + "\n", encoding="utf-8")


def test_existing_shift_writeback_and_start_behaviour_is_unchanged(tmp_path):
    assert compute(tmp_path) == json.loads(GOLDEN.read_text(encoding="utf-8"))
