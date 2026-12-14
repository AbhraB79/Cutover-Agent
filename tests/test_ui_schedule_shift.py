"""v0.28 Production Cutover page: the "Cutover start and schedule" section (preview, typed word, reason, DST
acknowledgement, lock reasons, alarm). The page only queues; the agent's handler is run here by the test."""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path

import pytest
import streamlit as st
from sqlalchemy import select
from sqlalchemy.orm import Session
from streamlit.testing.v1 import AppTest

from cutover.clock import SystemClock
from cutover.config import get_settings
from cutover.db import ControlRequest, Event, Task, init_db, make_engine, set_state
from cutover.engine import control_requests as cr
from cutover.engine import schedule_shift as ss
from cutover.engine.plan_watch import check_plan_file
from cutover.engine.test_lab import HANDLERS
from plan_helpers import write_plan
from test_shift_dates import task
from ui_helpers import as_viewer

PC_PAGE = str(Path(__file__).resolve().parents[1] / "src" / "cutover" / "ui" / "views" / "production_cutover.py")


def rows(day: int = 1, month: int = 6):
    return [task("A", **{"Start Date": datetime(2030, month, day), "Start Time": "08:00",
                         "End Date": datetime(2030, month, day), "End Time": "10:00"}),
            task("B", Predecessors="A")]


@pytest.fixture
def ui(tmp_path, monkeypatch):
    def setup(plan_rows=None, start="2030-06-01T08:00", tz="Asia/Kolkata"):  # noqa: ANN001, ANN202
        plan = write_plan(tmp_path / "plan.xlsx", plan_rows or rows())
        t = plan.stat().st_mtime - 120
        os.utime(plan, (t, t))
        db = tmp_path / "db.sqlite"
        monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db}")
        monkeypatch.setenv("PLAN_PATH", str(plan))
        monkeypatch.setenv("CUTOVER_START", start)
        monkeypatch.setenv("TIMEZONE", tz)
        get_settings.cache_clear()
        st.cache_resource.clear()
        engine = make_engine(f"sqlite:///{db}")
        init_db(engine)
        assert check_plan_file(engine, get_settings(), SystemClock(get_settings().tz), plan) == "imported"
        return engine, plan

    yield setup
    get_settings.cache_clear()
    st.cache_resource.clear()


def page() -> AppTest:
    return as_viewer(AppTest.from_file(PC_PAGE, default_timeout=30), "Cutover Manager", unlocked=True)


def metric(at: AppTest, label: str) -> str:
    return next(m.value for m in at.metric if m.label == label)


def labels(at: AppTest) -> list[str]:
    return [m.label for m in at.metric]


def test_preview_queue_and_the_agent_moves_plan_and_start(ui):
    engine, plan = ui()
    at = page().run()
    assert metric(at, "Cutover start") == "2030-06-01 08:00" and metric(at, "Schedule") == "open"
    assert "Plan first start" not in labels(at) and metric(at, "Write-back") == "off"
    at.radio(key="pc_shift_mode").set_value("Shift by hours / days").run()
    at.number_input(key="pc_shift_amount").set_value(2).run()
    at.selectbox(key="pc_shift_unit").set_value("days").run()
    raw = plan.read_bytes()
    at.button(key="pc_shift_preview").click().run()
    assert plan.read_bytes() == raw  # a preview writes nothing
    assert metric(at, "Tasks shifted") == "1" and metric(at, "Date cells written") == "2"
    assert metric(at, "Cutover start: old → new") == "2030-06-01 08:00 → 2030-06-03 08:00"
    assert metric(at, "Plan last end: old → new") == "2030-06-01 10:00 → 2030-06-03 10:00"
    assert at.button(key="pc_shift_go").disabled  # no word typed yet
    with Session(engine) as s:
        assert s.scalars(select(ControlRequest)).all() == []
    at.text_area(key="pc_shift_reason").input("Steering committee moved go-live").run()
    at.text_input(key="pc_shift_word").input(ss.SHIFT_CONFIRM).run()
    at.button(key="pc_shift_go").click().run()
    assert any("queued" in s.value for s in at.success)
    cr.run_pending(engine, get_settings(), SystemClock(get_settings().tz), HANDLERS)
    at = page().run()
    assert metric(at, "Cutover start") == "2030-06-03 08:00"
    with Session(engine) as s:
        first = ss.schedule_overview(s, get_settings()).first_start
    assert f"{first.astimezone(get_settings().tz):%Y-%m-%d %H:%M}" == "2030-06-03 08:00"
    assert any("Production Cutover (schedule shift)" in c.value.replace("\\", "") for c in at.caption)
    assert any("request" in c.value and "done" in c.value for c in at.caption)
    with Session(engine) as s:
        ev = s.scalars(select(Event).where(Event.event_type == ss.EVENT_SHIFTED)).one()
    assert ev.actor == "ui:Cutover Manager" and json.loads(ev.after_json)["delta_minutes"] == 2 * 24 * 60


def test_a_wrong_word_or_no_reason_is_refused_on_the_page(ui):
    engine, _ = ui()
    at = page().run()
    at.radio(key="pc_shift_mode").set_value("Shift by hours / days").run()
    at.number_input(key="pc_shift_amount").set_value(3).run()
    at.button(key="pc_shift_preview").click().run()
    at.text_input(key="pc_shift_word").input(ss.SHIFT_CONFIRM).run()
    at.button(key="pc_shift_go").click().run()
    assert any("reason is required" in e.value for e in at.error)
    at.text_area(key="pc_shift_reason").input("r").run()
    at.text_input(key="pc_shift_word").input("shift").run()
    at.button(key="pc_shift_go").click().run()
    assert any(ss.SHIFT_CONFIRM in e.value for e in at.error)
    with Session(engine) as s:
        assert s.scalars(select(ControlRequest)).all() == []


def test_locked_reasons_are_shown_and_nothing_can_be_queued(ui):
    engine, _ = ui()
    with Session(engine) as s, s.begin():
        s.get(Task, "A").status = "In Progress"
    at = page().run()
    assert metric(at, "Schedule") == "locked"
    assert any("no longer Not Started" in i.value for i in at.info)
    at.radio(key="pc_shift_mode").set_value("Shift by hours / days").run()
    at.number_input(key="pc_shift_amount").set_value(1).run()
    at.button(key="pc_shift_preview").click().run()
    assert any("Not possible" in e.value for e in at.error)
    assert not [b for b in at.button if b.key == "pc_shift_go"]


def test_a_daylight_saving_crossing_needs_the_checkbox(ui):
    engine, _ = ui(rows(day=9, month=3), start="2030-03-09T08:00", tz="America/New_York")
    at = page().run()
    at.radio(key="pc_shift_mode").set_value("Shift by hours / days").run()
    at.number_input(key="pc_shift_amount").set_value(1).run()
    at.selectbox(key="pc_shift_unit").set_value("days").run()
    at.button(key="pc_shift_preview").click().run()
    assert any("daylight-saving" in w.value and "1 task(s)" in w.value for w in at.warning)
    at.text_area(key="pc_shift_reason").input("r").run()
    at.text_input(key="pc_shift_word").input(ss.SHIFT_CONFIRM).run()
    at.button(key="pc_shift_go").click().run()
    assert any("acknowledge" in e.value for e in at.error)
    at.checkbox(key="pc_shift_dst").check().run()
    at.button(key="pc_shift_go").click().run()
    with Session(engine) as s:
        req = s.scalars(select(ControlRequest)).one()
    assert json.loads(req.params_json)["dst_acknowledged"] is True


def test_the_alarm_is_shown_and_cleared_with_the_word_and_a_reason(ui):
    engine, _ = ui()
    with Session(engine) as s, s.begin():
        set_state(s, ss.ALARM_KEY, json.dumps({"why": "read-back mismatch", "backup": "schedule-x-plan.xlsx"}))
    at = page().run()
    assert any("ALARM" in e.value and "mismatch" in e.value for e in at.error)
    assert metric(at, "Schedule") == "locked"
    at.text_input(key="pc_alarm_word").input(ss.ALARM_CONFIRM).run()
    at.button(key="pc_alarm_clear").click().run()
    assert any("reason is required" in e.value for e in at.error)
    at.text_input(key="pc_alarm_reason").input("checked the file").run()
    at.button(key="pc_alarm_clear").click().run()
    at = page().run()
    assert not any("ALARM" in e.value for e in at.error) and metric(at, "Schedule") == "open"


# --- the top row and the "first planned start before the cutover start" note ------------------------------------

def before_note(at: AppTest) -> list[str]:
    return [w.value for w in at.warning if "first planned start" in w.value]


def test_top_row_has_no_plan_first_start_or_last_end(ui):
    ui()
    at = page().run()
    shown = labels(at)
    assert {"Cutover start", "Write-back", "Schedule"} <= set(shown)
    assert "Plan first start" not in shown and "Plan last end" not in shown
    assert any("dated task(s)" in c.value and "Asia/Kolkata" in c.value for c in at.caption)


def test_note_when_first_planned_start_is_before_the_cutover_start(ui):
    ui(start="2030-06-01T09:00")  # task A starts 08:00
    at = page().run()
    notes = before_note(at)
    assert len(notes) == 1
    assert "(2030-06-01 08:00) is before the cutover start (2030-06-01 09:00)" in notes[0]
    assert "planned to begin before the cutover begins" in notes[0]


@pytest.mark.parametrize("start", ["2030-06-01T08:00", "2030-06-01T07:00"])  # equal, plan after the start
def test_no_note_when_first_planned_start_is_at_or_after_the_cutover_start(ui, start):
    ui(start=start)
    assert before_note(page().run()) == []


def test_note_compares_instants_not_wall_clock_across_days(ui):
    """New York: A starts 2030-06-01 22:00 local = 06-02 02:00 UTC; cutover 23:00 local = 06-02 03:00 UTC.
    Stored UTC (06-02 02:00) against the local wall clock (06-01 23:00) would wrongly say 'after'."""
    plan_rows = [task("A", **{"Start Date": datetime(2030, 6, 1), "Start Time": "22:00",
                              "End Date": datetime(2030, 6, 1), "End Time": "23:00"}),
                 task("B", Predecessors="A")]
    ui(plan_rows, start="2030-06-01T23:00", tz="America/New_York")
    notes = before_note(page().run())
    assert len(notes) == 1 and "(2030-06-01 22:00) is before the cutover start (2030-06-01 23:00)" in notes[0]


def test_preview_still_shows_first_start_and_last_end_old_to_new(ui):
    ui()
    at = page().run()
    at.radio(key="pc_shift_mode").set_value("Shift by hours / days").run()
    at.number_input(key="pc_shift_amount").set_value(2).run()
    at.selectbox(key="pc_shift_unit").set_value("hours").run()
    at.button(key="pc_shift_preview").click().run()
    assert metric(at, "Plan first start: old → new") == "2030-06-01 08:00 → 2030-06-01 10:00"
    assert metric(at, "Plan last end: old → new") == "2030-06-01 10:00 → 2030-06-01 12:00"
