"""Phase 11 Test lab - "shift all planned dates by the same change": the narrow Excel adapter
method, the read-only preview, and the agent handler (test mode only, preview-bound, default off)."""

import json
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

import openpyxl
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from cutover.adapters.plan_excel import ExcelPlanSource
from cutover.db import Event, Task, init_db, make_engine
from cutover.engine import control_requests as cr
from cutover.engine.cutover_start import effective_cutover_start
from cutover.engine.plan_import import combine_datetime
from cutover.engine.plan_store import run_import
from cutover.engine.plan_watch import check_plan_file
from cutover.engine.test_lab import HANDLERS, shift_preview
from plan_helpers import FixedClock, write_plan
from test_followup_runner import IST, T1, at, settings as fu_settings

NY = ZoneInfo("America/New_York")


def task(task_id, **cells):
    return {"Task ID": task_id, "Task Name": f"Task {task_id}", "Stream": "Basis", "Primary Email": T1,
            "Duration": "2h", "Status": "Not Started", **cells}


def cells(plan) -> dict[str, dict]:
    """Raw date/time cells per Task ID (and the section row under its name)."""
    wb = openpyxl.load_workbook(plan)
    ws = wb.active
    h = [c.value for c in ws[1]]
    out = {}
    for r in ws.iter_rows(min_row=2, values_only=True):
        rec = dict(zip(h, r, strict=True))
        out[rec["Task ID"] or rec["Task Name"]] = rec
    wb.close()
    return out


def moment(rec, which, tz=IST):
    return combine_datetime(rec[f"{which} Date"], rec[f"{which} Time"], tz)


# --- the adapter method -----------------------------------------------------------------------------------


def test_shift_moves_every_kind_of_date_cell_and_nothing_else(tmp_path):
    plan = write_plan(tmp_path / "plan.xlsx", [
        task("A", **{"Start Date": datetime(2026, 12, 5), "Start Time": "08:00",
                     "End Date": datetime(2026, 12, 5), "End Time": "10:00"}),
        task("B", **{"Start Date": datetime(2026, 12, 5, 9, 30)}),                  # time inside the date cell
        task("C", **{"Start Date": "05.12.2026", "Start Time": time(8, 0)}),         # text date, time value
        task("D"),                                                                   # no dates
        {"Task Name": "SECTION 2", "Start Date": datetime(2026, 12, 1), "Start Time": "07:00"},  # no Task ID
        task("E", **{"Start Date": "not a date", "Start Time": "08:00"}),
    ])
    before = cells(plan)
    res = ExcelPlanSource(plan).shift_dates(timedelta(days=1, hours=2), IST)
    assert (res.rows_shifted, res.skipped) == (3, ["E"])
    after = cells(plan)
    d = timedelta(days=1, hours=2)
    for tid, which in (("A", "Start"), ("A", "End"), ("B", "Start"), ("C", "Start")):
        assert moment(after[tid], which) == moment(before[tid], which) + d, (tid, which)
    assert after["A"]["Start Time"] == "10:00" and isinstance(after["C"]["Start Time"], time)  # same kind
    assert after["D"] == before["D"] and after["E"] == before["E"] and after["SECTION 2"] == before["SECTION 2"]
    for tid in "ABC":  # only the four date/time columns changed
        changed = {k for k in before[tid] if before[tid][k] != after[tid][k]}
        assert changed <= {"Start Date", "Start Time", "End Date", "End Time"}, tid


def test_shift_across_daylight_saving_keeps_the_real_distance(tmp_path):
    plan = write_plan(tmp_path / "plan.xlsx", [task("A", **{"Start Date": datetime(2026, 3, 7), "Start Time": "08:00"})])
    ExcelPlanSource(plan).shift_dates(timedelta(hours=24), NY)  # DST starts 8 March 2026 in New York
    new = moment(cells(plan)["A"], "Start", NY)
    assert new == datetime(2026, 3, 8, 9, 0, tzinfo=NY)  # 24 real hours later = 09:00 local
    assert new.astimezone(UTC) - datetime(2026, 3, 7, 8, 0, tzinfo=NY).astimezone(UTC) == timedelta(hours=24)


def test_sample_plan_has_no_dates_and_is_left_unchanged(sample_copy):
    before = sample_copy.read_bytes()
    assert ExcelPlanSource(sample_copy).shift_dates(timedelta(hours=3), IST).rows_shifted == 0
    assert sample_copy.read_bytes() == before


# --- preview and the agent handler -------------------------------------------------------------------------


@pytest.fixture
def lab(tmp_path):
    plan = write_plan(tmp_path / "plan.xlsx", [
        task("A", **{"Start Date": datetime(2026, 12, 5), "Start Time": "08:00"}),
        task("B", Predecessors="A")])
    settings = fu_settings(cutover_start="2026-12-05T08:00").model_copy(update={
        "database_url": f"sqlite:///{tmp_path / 'db.sqlite'}", "plan_path": str(plan)})
    engine = make_engine(settings.database_url)
    init_db(engine)
    clock = FixedClock(at(7))
    run_import(engine, ExcelPlanSource(plan), settings, clock, actor="test")
    yield engine, settings, clock, plan
    engine.dispose()


def planned_start(engine, tid="A"):
    with Session(engine) as s:
        return s.get(Task, tid).planned_start_utc


def preview_of(lab, new_start):
    engine, settings, _, _ = lab
    with Session(engine) as s:
        return shift_preview(s, settings, new_start)


def request(lab, settings=None, **params):
    engine, base, clock, _ = lab
    params.setdefault("confirm", "START")
    cr.enqueue(engine, kind=cr.SET_CUTOVER_START, params=params, requested_by="ui:Cutover Manager", clock=clock)
    cr.run_pending(engine, settings or base, clock, HANDLERS)
    return cr.request_views(engine)[0]


def test_preview_counts_dated_tasks_and_the_change(lab):
    pv = preview_of(lab, at(10, 30) + timedelta(seconds=10))  # seconds are rounded away
    assert (pv.possible, pv.delta, pv.dated_tasks) == (True, timedelta(hours=2, minutes=30), 1)


def test_preview_explains_when_it_is_impossible(lab, tmp_path):
    engine, settings, _, _ = lab
    with Session(engine) as s:
        assert "CUTOVER_START is not set" in shift_preview(s, settings, None).why_not
        assert "no current cutover start" in shift_preview(
            s, settings.model_copy(update={"cutover_start": None}), at(9)).why_not
    undated = tmp_path / "undated.xlsx"
    write_plan(undated, [task("A")])
    run_import(engine, ExcelPlanSource(undated), settings, FixedClock(at(7)), actor="test")
    pv = preview_of(lab, at(9))
    assert not pv.possible and "no task in the plan has planned dates" in pv.why_not


def test_shift_with_a_matching_preview_moves_excel_and_db(lab, tmp_path):
    engine, settings, clock, plan = lab
    pv = preview_of(lab, at(10))
    view = request(lab, mode="at", at=at(10).isoformat(), shift_dates=True,
                   preview={"delta_seconds": int(pv.delta.total_seconds()), "tasks": pv.dated_tasks})
    assert view.state == "done", view.result
    assert view.result["shift"]["shifted_tasks"] == 1 and view.result["shift"]["delta_seconds"] == 7200
    assert moment(cells(plan)["A"], "Start") == at(10)
    assert planned_start(engine) == datetime(2026, 12, 5, 4, 30)  # 10:00 IST in naive UTC
    assert (tmp_path / "backups" / view.result["shift"]["plan_backup"]).exists()
    with Session(engine) as s:
        assert effective_cutover_start(s, settings)[0] == at(10)
        [ev] = s.scalars(select(Event).where(Event.event_type == "cutover_start_set")).all()
    assert json.loads(ev.after_json)["shift"]["shifted_tasks"] == 1  # one event carries the shift
    future = (datetime.now() + timedelta(hours=1)).timestamp()
    assert check_plan_file(engine, settings, clock, path=plan, now_real=future) is None  # no re-import loop


def _unchanged(lab, plan_bytes, start_before, tmp_path):
    engine, settings, _, plan = lab
    assert plan.read_bytes() == plan_bytes and planned_start(engine) == start_before
    assert not (tmp_path / "backups").exists()


@pytest.mark.parametrize("preview, match", [
    (None, "preview is missing"),
    ({"delta_seconds": 7200}, "preview is missing"),
    ({"delta_seconds": 7200, "tasks": 5}, "changed since the preview"),
    ({"delta_seconds": 3600, "tasks": 1}, "changed since the preview"),
])
def test_a_missing_or_stale_preview_is_refused(lab, tmp_path, preview, match):
    engine, _, _, plan = lab
    before = plan.read_bytes(), planned_start(engine)
    view = request(lab, mode="at", at=at(10).isoformat(), shift_dates=True, preview=preview)
    assert view.state == "refused" and match in view.result["reason"]
    _unchanged(lab, *before, tmp_path)
    with Session(engine) as s:
        assert effective_cutover_start(s, lab[1])[0] == at(8)  # the start did not change either


@pytest.mark.parametrize("update", [{"mail_provider": "imap_smtp"}, {"chat_provider": "teams"}, {"dry_run": False}])
def test_shift_is_test_mode_only(lab, tmp_path, update):
    engine, settings, _, plan = lab
    before = plan.read_bytes(), planned_start(engine)
    view = request(lab, settings.model_copy(update=update), mode="at", at=at(10).isoformat(), shift_dates=True,
                   preview={"delta_seconds": 7200, "tasks": 1})
    assert view.state == "refused" and "test-mode only" in view.result["reason"]
    _unchanged(lab, *before, tmp_path)


@pytest.mark.parametrize("flag", [None, False, "yes", 1])
def test_without_an_explicit_true_nothing_is_shifted(lab, tmp_path, flag):
    engine, _, _, plan = lab
    before = plan.read_bytes(), planned_start(engine)
    params = {"mode": "at", "at": at(10).isoformat()}
    if flag is not None:
        params["shift_dates"] = flag
    assert request(lab, **params).state == "done"
    _unchanged(lab, *before, tmp_path)


def test_now_plus_drift_within_tolerance_is_accepted(lab):
    engine, _, clock, plan = lab
    pv = preview_of(lab, at(7) + timedelta(minutes=90))  # previewed at 07:00 for "now + 90"
    clock.dt = at(7, 2)  # the agent runs it two minutes later
    view = request(lab, mode="now_plus", minutes=90, shift_dates=True,
                   preview={"delta_seconds": int(pv.delta.total_seconds()), "tasks": pv.dated_tasks})
    assert view.state == "done", view.result
    assert moment(cells(plan)["A"], "Start") == at(8, 32)  # start 08:00 -> 07:02 + 90 min: shifted by 32 min


def test_import_failure_after_the_shift_restores_the_plan(lab, monkeypatch):
    engine, _, _, plan = lab
    before = plan.read_bytes()
    from cutover.engine import test_lab

    real_import = test_lab.run_import

    def failing(*a, **kw):
        rep = real_import(*a, **kw)
        rep.ok, rep.fatal = False, "simulated import failure"
        return rep

    monkeypatch.setattr(test_lab, "run_import", failing)
    pv = preview_of(lab, at(10))
    view = request(lab, mode="at", at=at(10).isoformat(), shift_dates=True,
                   preview={"delta_seconds": int(pv.delta.total_seconds()), "tasks": pv.dated_tasks})
    assert view.state == "failed" and "previous plan was restored" in view.result["error"]
    assert plan.read_bytes() == before
