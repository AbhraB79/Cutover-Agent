"""Test lab page (Streamlit AppTest, headless): Cutover Manager only, admin password + typed
confirmation, and it only ENQUEUES requests - the agent executes them."""

import io
import json
from datetime import datetime, time
from pathlib import Path

import openpyxl
import pytest
import streamlit as st
from sqlalchemy import select
from sqlalchemy.orm import Session
from streamlit.testing.v1 import AppTest

from cutover.adapters.plan_excel import ExcelPlanSource
from cutover.clock import SimulatedClock
from cutover.config import get_settings
from cutover.db import ControlRequest, Task, init_db, make_engine
from cutover.engine import control_requests as cr
from cutover.engine.plan_store import run_import
from plan_helpers import write_plan
from ui_helpers import as_viewer, manager

PAGE = str(Path(__file__).resolve().parents[1] / "src" / "cutover" / "ui" / "views" / "test_lab.py")
T1 = "tester1@example.com"


def plan_rows(extra=()):
    return [{"Task ID": "A", "Task Name": "Open client", "Stream": "Basis", "Primary Email": T1, "Duration": "2h",
             "Start Date": datetime(2026, 12, 5), "Start Time": "08:00", "Status": "Not Started"},
            {"Task ID": "B", "Task Name": "Load data", "Stream": "Basis", "Primary Email": T1, "Duration": "2h",
             "Predecessors": "A", "Status": "Not Started"}, *extra]


@pytest.fixture
def lab(tmp_path, monkeypatch):
    plan = write_plan(tmp_path / "plan.xlsx", plan_rows())
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'ui.db'}")
    monkeypatch.setenv("PLAN_PATH", str(plan))
    monkeypatch.setenv("ALLOWLIST_EMAILS", T1)
    monkeypatch.setenv("CUTOVER_START", "2026-12-05T08:00")
    get_settings.cache_clear()
    st.cache_resource.clear()
    settings = get_settings()
    engine = make_engine(settings.database_url)
    init_db(engine)
    run_import(engine, ExcelPlanSource(plan), settings, SimulatedClock(engine, settings.tz), actor="test")
    yield engine, tmp_path
    engine.dispose()
    get_settings.cache_clear()
    st.cache_resource.clear()


def requests(engine) -> list[ControlRequest]:
    with Session(engine) as s:
        return list(s.scalars(select(ControlRequest).order_by(ControlRequest.id)))


def statuses(engine) -> dict[str, str]:
    with Session(engine) as s:
        return {t.task_id: t.status for t in s.scalars(select(Task))}


def texts(at) -> str:
    parts = [e.value for kind in ("markdown", "caption", "info", "warning", "success", "error") for e in getattr(at, kind)]
    return "\n".join(str(p) for p in parts)


def run(at):
    at.run()
    assert not at.exception, at.exception
    return at


def keys(at, kind) -> set[str]:
    return {w.key for w in getattr(at, kind)}


# --- access ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("role", ["Leadership", "Workstream Lead", "Assignee"])
def test_other_roles_see_no_test_lab(lab, role):
    at = run(as_viewer(AppTest.from_file(PAGE, default_timeout=30), role))
    assert "Access denied: the Test lab page is for the Cutover Manager only" in texts(at)
    assert "lab_reset" not in keys(at, "button") and "Effective:" not in texts(at)


def test_a_locked_manager_is_not_the_cutover_manager(lab):
    """Phase 10b: without the admin password there is no Cutover Manager viewer, so no Test lab."""
    at = run(as_viewer(AppTest.from_file(PAGE, default_timeout=30), "Cutover Manager"))
    assert "Access denied" in texts(at) and "Effective:" not in texts(at)
    assert {"lab_reset", "lab_reload", "lab_start"}.isdisjoint(keys(at, "button"))


# --- agent status ----------------------------------------------------------------------------------------


def test_says_requests_wait_when_no_agent_is_running(lab):
    engine, _ = lab
    at = run(manager(PAGE))
    assert "requests wait for the agent" in texts(at)
    at.text_input(key="lab_reset_confirm").input("RESET")
    run(at)
    at.button(key="lab_reset").click()
    run(at)
    assert "Waiting for the agent" in texts(at)
    assert "pending: waiting for the agent" in at.dataframe[0].value["State"].tolist()


def test_says_agent_running_when_it_holds_the_lease(lab):
    from cutover.agent.lease import acquire

    engine, _ = lab
    assert acquire(engine, "agent-1", 60)
    assert "Agent running" in texts(run(manager(PAGE)))


# --- a. reset --------------------------------------------------------------------------------------------


def test_reset_enqueues_one_request_and_changes_nothing_else(lab):
    engine, _ = lab
    before = statuses(engine)
    at = run(manager(PAGE))
    assert at.button(key="lab_reset").disabled  # no confirmation yet
    at.text_input(key="lab_reset_confirm").input("reset")
    run(at)
    assert at.button(key="lab_reset").disabled  # wrong word
    at.text_input(key="lab_reset_confirm").input("RESET")
    run(at)
    at.button(key="lab_reset").click()
    run(at)
    [req] = requests(engine)
    assert (req.kind, req.state, json.loads(req.params_json)) == (cr.RESET_TEST, cr.PENDING, {"confirm": "RESET"})
    assert req.requested_by == "ui:Cutover Manager"
    assert statuses(engine) == before  # the page did not reset anything itself


def test_reset_is_not_offered_outside_test_mode(lab, monkeypatch):
    monkeypatch.setenv("DRY_RUN", "false")
    get_settings.cache_clear()
    at = run(manager(PAGE))
    assert "Reset is not available: DRY_RUN is false" in texts(at)
    assert "lab_reset" not in keys(at, "button")
    assert at.radio(key="lab_reload_source").options == ["Current file"]  # no upload outside test mode
    assert at.checkbox(key="lab_shift").disabled


# --- b. reload -------------------------------------------------------------------------------------------


def _bad_workbook() -> bytes:
    wb = openpyxl.Workbook()
    wb.active.append(["Nothing", "useful"])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_an_invalid_upload_shows_the_report_and_cannot_be_submitted(lab):
    engine, _ = lab
    at = run(manager(PAGE))
    at.radio(key="lab_reload_source").set_value("Upload a new .xlsx")
    run(at)
    at.file_uploader(key="lab_upload").upload("bad.xlsx", _bad_workbook())
    run(at)
    at.text_input(key="lab_reload_confirm").input("RELOAD")
    run(at)
    assert any("FAILED" in e.value for e in at.error)
    assert at.button(key="lab_reload").disabled and requests(engine) == []


def test_a_valid_upload_is_enqueued_with_the_file(lab):
    engine, tmp_path = lab
    data = write_plan(tmp_path / "v2.xlsx", plan_rows([{"Task ID": "C", "Task Name": "Post", "Primary Email": T1,
                                                         "Duration": "1h", "Status": "Not Started"}])).read_bytes()
    at = run(manager(PAGE))
    at.radio(key="lab_reload_source").set_value("Upload a new .xlsx")
    run(at)
    at.file_uploader(key="lab_upload").upload("v2.xlsx", data)
    run(at)
    assert "Validation report" in texts(at)
    at.radio(key="lab_reload_statuses").set_value("Reset statuses (new test cycle)")
    at.text_input(key="lab_reload_confirm").input("RELOAD")
    run(at)
    at.button(key="lab_reload").click()
    run(at)
    [req] = requests(engine)
    assert json.loads(req.params_json) == {"confirm": "RELOAD", "source": "upload", "statuses": "reset"}
    assert (req.payload_name, req.payload) == ("v2.xlsx", data)
    assert set(statuses(engine)) == {"A", "B"}  # not imported by the page


def test_reload_current_file_keep(lab):
    engine, _ = lab
    at = run(manager(PAGE))
    at.text_input(key="lab_reload_confirm").input("RELOAD")
    run(at)
    at.button(key="lab_reload").click()
    run(at)
    [req] = requests(engine)
    assert json.loads(req.params_json) == {"confirm": "RELOAD", "source": "current", "statuses": "keep"}
    assert req.payload is None


# --- c. cutover start ------------------------------------------------------------------------------------


def test_cutover_start_shows_value_source_and_timezone(lab):
    at = run(manager(PAGE))
    t = texts(at)
    assert "2026-12-05 08:00 (Asia/Kolkata)" in t and "CUTOVER_START (environment)" in t
    assert at.date_input(key="lab_start_date").label == "Date (Asia/Kolkata)"
    assert at.time_input(key="lab_start_time").label == "Time (Asia/Kolkata)"


def test_shift_is_off_by_default_and_sends_the_preview(lab):
    engine, _ = lab
    at = run(manager(PAGE))
    assert at.checkbox(key="lab_shift").value is False and not at.checkbox(key="lab_shift").disabled
    at.time_input(key="lab_start_time").set_value(time(10, 0))
    run(at)
    at.checkbox(key="lab_shift").check()
    run(at)
    assert "1 task(s) with planned dates will move by +2 h" in texts(at)
    at.text_input(key="lab_start_confirm").input("START")
    run(at)
    at.button(key="lab_start").click()
    run(at)
    [req] = requests(engine)
    params = json.loads(req.params_json)
    assert params["mode"] == "at" and params["at"].startswith("2026-12-05T10:00:00+05:30")
    assert params["shift_dates"] is True and params["preview"] == {"delta_seconds": 7200, "tasks": 1}


def test_cutover_start_without_shift_and_now_plus(lab):
    engine, _ = lab
    at = run(manager(PAGE))
    at.radio(key="lab_start_mode").set_value("Now + N minutes")
    run(at)
    at.number_input(key="lab_start_minutes").set_value(30)
    at.text_input(key="lab_start_confirm").input("START")
    run(at)
    at.button(key="lab_start").click()
    run(at)
    [req] = requests(engine)
    assert json.loads(req.params_json) == {"confirm": "START", "mode": "now_plus", "minutes": 30}


# --- the page never writes itself ----------------------------------------------------------------------


def test_the_page_never_calls_an_engine_write_function(lab, monkeypatch, tmp_path):
    def forbidden(*a, **kw):
        raise AssertionError("the Test lab page must only enqueue")

    from cutover.engine import cutover_start, plan_store, test_lab

    for mod, name in ((test_lab, "reset_test"), (test_lab, "reload_plan"), (test_lab, "delete_old_cycles"),
                      (test_lab, "start_new_cycle"), (cutover_start, "set_cutover_start"),
                      (plan_store, "run_import"), (ExcelPlanSource, "update_tasks"),
                      (ExcelPlanSource, "shift_dates")):
        monkeypatch.setattr(mod, name, forbidden)
    engine, _ = lab
    at = run(manager(PAGE))
    for confirm_key, word, button in (("lab_reset_confirm", "RESET", "lab_reset"),
                                      ("lab_reload_confirm", "RELOAD", "lab_reload"),
                                      ("lab_start_confirm", "START", "lab_start")):
        at.text_input(key=confirm_key).input(word)
        run(at)
        at.button(key=button).click()
        run(at)
    assert [r.kind for r in requests(engine)] == [cr.RESET_TEST, cr.RELOAD_PLAN, cr.SET_CUTOVER_START]


# --- Phase 12: summary-task errors and warnings in the reload / upload report ---------------------------


def test_reload_report_shows_summary_task_errors_and_warnings(tmp_path, monkeypatch):
    from plan_helpers import SUMMARY_HEADERS, summary_task

    rows = [summary_task("P", mode="Auto", duration=None), summary_task("C", parent="P"),
            summary_task("X", parent="NOPE"), summary_task("M"), summary_task("K", parent="M")]
    plan = write_plan(tmp_path / "plan.xlsx", rows, headers=SUMMARY_HEADERS)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'ui.db'}")
    monkeypatch.setenv("PLAN_PATH", str(plan))
    get_settings.cache_clear()
    st.cache_resource.clear()
    settings = get_settings()
    engine = make_engine(settings.database_url)
    init_db(engine)
    run_import(engine, ExcelPlanSource(plan), settings, SimulatedClock(engine, settings.tz), actor="test")
    try:
        at = run(manager(PAGE))
        assert "Latest import report" in texts(at)
        codes = {c for df in at.dataframe if "Code" in df.value.columns for c in df.value["Code"].tolist()}
        assert {"unknown_parent", "summary_manual"} <= codes
    finally:
        engine.dispose()
        get_settings.cache_clear()
        st.cache_resource.clear()


def test_upload_validation_reports_summary_task_problems(tmp_path):
    from cutover.engine.plan_import import summary_items
    from cutover.engine.test_lab import validate_upload
    from plan_helpers import SUMMARY_HEADERS, summary_task

    rows = [summary_task("A", parent="B"), summary_task("B", parent="A"), summary_task("Q", mode="Auto")]
    data = write_plan(tmp_path / "up.xlsx", rows, headers=SUMMARY_HEADERS).read_bytes()
    report = validate_upload("up.xlsx", data, get_settings())
    assert {(i.level, i.code) for i in summary_items(report)} == {("error", "parent_cycle"),
                                                                ("warning", "auto_without_children")}
    assert set(report.quarantined) == {"A", "B"}
