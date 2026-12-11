"""v0.28 production schedule shift: where a shifted time is written (time_cells=True), and the preview warnings.

A date cell whose number format shows no time (yyyy-mm-dd), next to a blank Time cell, keeps a plain date and the
time goes into the Time cell; a date cell whose format shows a time keeps it; filled Time cells and text dates are
written exactly as the Test lab writes them (its own behaviour is pinned by tests/test_schedule_shift_golden.py)."""

from __future__ import annotations

import io
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import openpyxl
import pytest
from sqlalchemy.orm import Session

from cutover.adapters.plan_excel import (ExcelPlanSource, format_shows_time, schedule_findings, sheet_values,
                                         shift_workbook_bytes)
from cutover.engine import control_requests as cr
from cutover.engine import schedule_shift as ss
from cutover.engine.plan_import import build_plan
from cutover.engine.plan_watch import check_plan_file
from cutover.engine.test_lab import HANDLERS
from plan_helpers import write_plan
from test_schedule_shift import CM, FUTURE, make_env, request
from test_shift_dates import task

IST = ZoneInfo("Asia/Kolkata")
NY = ZoneInfo("America/New_York")
DATE_ONLY = "yyyy\\-mm\\-dd"  # the user's plan: date-only display
WITH_TIME = "yyyy-mm-dd hh:mm"
COLS = {"Start Date": 0, "Start Time": 0, "End Date": 0, "End Time": 0}


def plan_bytes(tmp_path, rows, fmt: str | None = DATE_ONLY) -> bytes:
    """A small plan; fmt (when given) is set on every real date cell of the Start Date / End Date columns."""
    path = write_plan(tmp_path / "p.xlsx", rows)
    book = openpyxl.load_workbook(path)
    ws = book.active
    head = {c.value: c.column for c in ws[1]}
    for r in range(2, ws.max_row + 1):
        for name in ("Start Date", "End Date"):
            cell = ws.cell(row=r, column=head[name])
            if fmt and isinstance(cell.value, datetime):
                cell.number_format = fmt
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def imported(data: bytes, tz: ZoneInfo) -> dict:
    """The importer's own reading (start, end) per Task ID."""
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "x.xlsx"
        p.write_bytes(data)
        result = build_plan(ExcelPlanSource(p).load_tasks(), tz=tz, day_hours=8, strict=False)
    return {t.task_id: (t.planned_start, t.planned_end) for t in result.tasks}


def cells(data: bytes) -> dict:
    ws = openpyxl.load_workbook(io.BytesIO(data)).active
    head = {c.value: c.column for c in ws[1]}
    return {ws.cell(row=r, column=head["Task ID"]).value: {k: ws.cell(row=r, column=head[k]).value for k in COLS}
            for r in range(2, ws.max_row + 1) if ws.cell(row=r, column=head["Task ID"]).value}


def moved(before: dict, after: dict, delta: timedelta) -> None:
    """after == before + delta as INSTANTS (aware + timedelta in Python is wall-clock arithmetic: add in UTC)."""
    def plus(v):  # noqa: ANN001, ANN202
        return v and (v.astimezone(UTC) + delta)
    for tid, (start, end) in before.items():
        assert after[tid] == (plus(start), plus(end)), tid


DATE_ROWS = [
    task("A", **{"Start Date": datetime(2026, 12, 11), "End Date": datetime(2026, 12, 11)}),  # date-only
    task("H", **{"Start Date": datetime(2026, 12, 11, 1, 30), "End Date": datetime(2026, 12, 11, 5, 30)}),  # hidden
]


# --- the format rule ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("fmt, shows", [
    ("yyyy\\-mm\\-dd", False), ("yyyy-mm-dd", False), ("dd/mm/yyyy", False), ("d-mmm-yy", False),
    ("mm-dd-yy", False), ("General", False), ('[$-409]dddd, mmmm d, yyyy', False), ('"hours" yyyy-mm-dd', False),
    ("yyyy-mm-dd h:mm:ss", True), ("yyyy-mm-dd hh:mm", True), ("m/d/yy h:mm AM/PM", True), ("[h]:mm", True),
    ("[Red]yyyy-mm-dd hh:mm", True), ("mm:ss", True),
])
def test_format_shows_time(fmt, shows):
    assert format_shows_time(fmt) is shows


# --- blank Time cells + a date-only format --------------------------------------------------------------------


@pytest.mark.parametrize("delta", [timedelta(hours=1, minutes=30), timedelta(days=2), timedelta(minutes=-45)])
def test_blank_time_cells_get_the_time_and_the_date_cells_stay_date_only(tmp_path, delta):
    data = plan_bytes(tmp_path, DATE_ROWS)
    before = imported(data, IST)
    new, outcome = shift_workbook_bytes(data, delta, IST, time_cells=True)
    moved(before, imported(new, IST), delta)
    for tid, row in cells(new).items():
        for date_key, time_key in (("Start Date", "Start Time"), ("End Date", "End Time")):
            d = row[date_key]
            assert d.time() == datetime.min.time(), (tid, date_key, d)  # date-only: no hidden time any more
            when = before[tid][0 if date_key == "Start Date" else 1] + delta
            assert row[time_key] == (None if when.strftime("%H:%M") == "00:00" else when.strftime("%H:%M"))
    assert outcome.result.rows_shifted == 2


def test_the_local_production_write_does_the_same_and_the_test_lab_does_not(tmp_path):
    data = plan_bytes(tmp_path, DATE_ROWS)
    prod, lab = tmp_path / "prod.xlsx", tmp_path / "lab.xlsx"
    prod.write_bytes(data)
    lab.write_bytes(data)
    delta = timedelta(hours=1, minutes=30)
    ExcelPlanSource(prod).shift_dates(delta, IST, time_cells=True)
    ExcelPlanSource(lab).shift_dates(delta, IST)  # default: the Test lab, unchanged
    assert cells(prod.read_bytes())["A"]["Start Time"] == "01:30"
    assert cells(lab.read_bytes())["A"] == {"Start Date": datetime(2026, 12, 11, 1, 30), "Start Time": None,
                                            "End Date": datetime(2026, 12, 11, 1, 30), "End Time": None}
    assert imported(prod.read_bytes(), IST) == imported(lab.read_bytes(), IST)  # the same instants
    assert sheet_values(shift_workbook_bytes(data, delta, IST)[0]) == sheet_values(lab.read_bytes())


def test_across_midnight(tmp_path):
    data = plan_bytes(tmp_path, [task("A", **{"Start Date": datetime(2026, 12, 11)})])
    new, _ = shift_workbook_bytes(data, timedelta(hours=-1), IST, time_cells=True)
    assert cells(new)["A"]["Start Date"] == datetime(2026, 12, 10) and cells(new)["A"]["Start Time"] == "23:00"
    new, _ = shift_workbook_bytes(data, timedelta(hours=25), IST, time_cells=True)
    assert cells(new)["A"]["Start Date"] == datetime(2026, 12, 12) and cells(new)["A"]["Start Time"] == "01:00"
    moved(imported(data, IST), imported(new, IST), timedelta(hours=25))


def test_across_a_daylight_saving_change(tmp_path):
    data = plan_bytes(tmp_path, [task("A", **{"Start Date": datetime(2026, 3, 8)})])  # 00:00 EST; 02:00 -> EDT
    new, outcome = shift_workbook_bytes(data, timedelta(days=1), NY, time_cells=True)
    assert cells(new)["A"]["Start Date"] == datetime(2026, 3, 9) and cells(new)["A"]["Start Time"] == "01:00"  # EDT
    moved(imported(data, NY), imported(new, NY), timedelta(days=1))
    assert outcome.moves[0].old.utcoffset() != outcome.moves[0].new.utcoffset()


# --- formats and layouts that stay as they are ------------------------------------------------------------------


def test_a_visible_time_format_keeps_the_time_in_the_date_cell(tmp_path):
    data = plan_bytes(tmp_path, DATE_ROWS, fmt=WITH_TIME)
    new, _ = shift_workbook_bytes(data, timedelta(hours=2), IST, time_cells=True)
    assert cells(new)["H"] == {"Start Date": datetime(2026, 12, 11, 3, 30), "Start Time": None,
                               "End Date": datetime(2026, 12, 11, 7, 30), "End Time": None}
    moved(imported(data, IST), imported(new, IST), timedelta(hours=2))
    assert sheet_values(new) == sheet_values(shift_workbook_bytes(data, timedelta(hours=2), IST)[0])


def test_filled_time_cells_and_text_dates_are_written_as_before(tmp_path):
    rows = [task("T", **{"Start Date": datetime(2026, 12, 11), "Start Time": "08:00",
                         "End Date": datetime(2026, 12, 11), "End Time": "10:00"}),
            task("X", **{"Start Date": "2026-12-11", "Start Time": None, "End Date": "11/12/2026"})]
    data = plan_bytes(tmp_path, rows)
    for delta in (timedelta(hours=3), timedelta(days=1, minutes=15)):
        prod = shift_workbook_bytes(data, delta, IST, time_cells=True)[0]
        assert sheet_values(prod) == sheet_values(shift_workbook_bytes(data, delta, IST)[0])
        moved(imported(data, IST), imported(prod, IST), delta)


# --- read-back verification compares instants ----------------------------------------------------------------


def test_verification_accepts_the_new_layout_and_refuses_a_wrong_instant(tmp_path):
    data = plan_bytes(tmp_path, DATE_ROWS)
    delta = timedelta(hours=1, minutes=30)
    prod = shift_workbook_bytes(data, delta, IST, time_cells=True)[0]
    lab = shift_workbook_bytes(data, delta, IST)[0]  # other layout, same instants
    assert ss._verified(data, prod, prod, delta, IST) == []
    assert ss._verified(data, prod, lab, delta, IST) == []
    wrong = shift_workbook_bytes(data, timedelta(hours=2), IST, time_cells=True)[0]
    assert any("differ" in p for p in ss._verified(data, prod, wrong, delta, IST))


def test_the_agent_shifts_a_date_only_local_plan_end_to_end(tmp_path):
    env = make_env(tmp_path, [task("A", Duration="4h", **{"Start Date": datetime(2026, 12, 5)})],
                   start="2026-12-05T00:00")
    engine, settings, clock, plan = env
    book = openpyxl.load_workbook(plan)
    head = {c.value: c.column for c in book.active[1]}
    book.active.cell(row=2, column=head["Start Date"]).number_format = DATE_ONLY
    book.save(plan)
    assert check_plan_file(engine, settings, clock, plan, now_real=FUTURE) == "imported"
    before = imported(plan.read_bytes(), IST)
    request(env, ss.preview_schedule_shift(Session(engine), CM, settings, clock, shift_minutes=90))
    cr.run_pending(engine, settings, clock, HANDLERS)
    view = cr.request_views(engine)[0]
    assert view.state == "done", view.result
    assert cells(plan.read_bytes())["A"]["Start Date"] == datetime(2026, 12, 5)
    assert cells(plan.read_bytes())["A"]["Start Time"] == "01:30"
    moved(before, imported(plan.read_bytes(), IST), timedelta(minutes=90))


# --- preview warnings (read-only, never block) --------------------------------------------------------------------


def test_findings_end_before_start_and_hidden_times(tmp_path):
    rows = [task("E", **{"Start Date": datetime(2026, 12, 9), "End Date": datetime(2026, 12, 8)}),
            task("H", **{"Start Date": datetime(2026, 12, 11, 1, 30)}),
            task("OK", **{"Start Date": datetime(2026, 12, 11), "Start Time": "01:30"})]
    assert schedule_findings(plan_bytes(tmp_path, rows), IST) == (["E"], ["H"])
    assert schedule_findings(plan_bytes(tmp_path, rows, fmt=WITH_TIME), IST) == (["E"], [])  # the time shows


def test_the_preview_warns_but_does_not_block(tmp_path):
    env = make_env(tmp_path, [task("E", **{"Start Date": datetime(2026, 12, 9), "End Date": datetime(2026, 12, 8)}),
                              task("H", **{"Start Date": datetime(2026, 12, 11, 1, 30)})], start="2026-12-09T00:00")
    engine, settings, clock, plan = env
    book = openpyxl.load_workbook(plan)
    head = {c.value: c.column for c in book.active[1]}
    for r in (2, 3):
        book.active.cell(row=r, column=head["Start Date"]).number_format = DATE_ONLY
    book.save(plan)
    assert check_plan_file(engine, settings, clock, plan, now_real=FUTURE) == "imported"
    pv = ss.preview_schedule_shift(Session(engine), CM, settings, clock, shift_minutes=60)
    assert pv.end_before_start == ("E",) and pv.hidden_times == ("H",)
    assert pv.possible, pv.reasons
