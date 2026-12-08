"""Smoke test of the Readiness page (Streamlit AppTest, headless)."""

from datetime import timedelta
from pathlib import Path

import pytest
import streamlit as st
from sqlalchemy import select
from sqlalchemy.orm import Session
from streamlit.testing.v1 import AppTest

from cutover.adapters.plan_excel import ExcelPlanSource
from cutover.clock import SimulatedClock
from cutover.config import get_settings
from cutover.db import Event, Task, is_paused, make_engine
from cutover.engine.plan_store import run_import
from ui_helpers import as_viewer, ladder_states, manager

PAGE = str(Path(__file__).resolve().parents[1] / "src" / "cutover" / "ui" / "views" / "readiness.py")


@pytest.fixture
def ui_engine(tmp_path, monkeypatch, sample_copy):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'ui.db'}")
    monkeypatch.setenv("PLAN_PATH", str(sample_copy))
    get_settings.cache_clear()
    st.cache_resource.clear()
    settings = get_settings()
    engine = make_engine(settings.database_url)
    from cutover.db import init_db
    init_db(engine)
    run_import(engine, ExcelPlanSource(sample_copy), settings, SimulatedClock(engine, settings.tz), actor="test")
    yield engine
    engine.dispose()
    get_settings.cache_clear()
    st.cache_resource.clear()


def _button(at, label):
    return next(b for b in at.button if b.label == label)


def _metrics(at):
    return {m.label: m.value for m in at.metric}


def test_readiness_page_controls(ui_engine):
    at = manager(PAGE).run()
    assert not at.exception
    m = _metrics(at)
    assert "Ready" not in m and m["Global pause"] == "off"  # Phase 14: the old Ready tile is gone
    unassigned_before = int(m["Unassigned ready"])
    assert unassigned_before > 0

    # time travel
    _button(at, "+1 hour").click().run()
    assert not at.exception
    assert SimulatedClock(ui_engine, get_settings().tz).offset() >= timedelta(hours=1)

    # pause needs a reason, then holds everything
    _button(at, "Pause agent").click().run()
    with Session(ui_engine) as s:
        assert not is_paused(s)
    at.text_input(key="pause_reason").input("incident drill")
    _button(at, "Pause agent").click().run()
    assert not at.exception
    m = _metrics(at)
    assert m["Global pause"] == "ON" and m["Unassigned ready"] == "0"
    assert m["Held by pause"] == str(unassigned_before)
    _button(at, "Resume agent").click().run()
    assert _metrics(at)["Global pause"] == "off"

    # status override releases successors
    at.selectbox[0].select("TS-PM-002")
    at.selectbox[1].select("Completed")
    at.text_input[1].input("confirmed on bridge call")
    _button(at, "Save status").click().run()  # form submit
    assert not at.exception
    assert any("Released successors" in s.value and "TS-LOG-001, TS-ABAP-001" in s.value for s in at.success)
    with Session(ui_engine) as s:
        assert s.get(Task, "TS-PM-002").status == "Completed"
        types = [e for (e,) in s.execute(select(Event.event_type))]
    assert {"clock_advanced", "pause_on", "pause_off", "task_status_override"} <= set(types)



@pytest.fixture
def followup_engine(tmp_path, monkeypatch):
    """A task notified 'now' whose planned end was yesterday: overdue, first reminder due in 20 min."""
    from datetime import datetime

    from cutover.adapters.mail_mock import MockMailProvider
    from cutover.db import init_db
    from cutover.engine.notifier import notify_ready
    from plan_helpers import write_plan

    t1 = "tester1@example.com"
    yesterday = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=1)
    path = write_plan(tmp_path / "p.xlsx", [{
        "Task ID": "A", "Task Name": "Open client", "System Details": "S4", "Cutover Phase": "Tech",
        "Primary Email": t1, "Start Date": yesterday, "Start Time": "08:00", "Duration": "2h",
        "Status": "Not Started"}])
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'ui.db'}")
    monkeypatch.setenv("PLAN_PATH", str(path))
    monkeypatch.setenv("ALLOWLIST_EMAILS", t1)
    monkeypatch.setenv("CUTOVER_MANAGER_EMAIL", t1)
    get_settings.cache_clear()
    st.cache_resource.clear()
    settings = get_settings()
    engine = make_engine(settings.database_url)
    init_db(engine)
    clock = SimulatedClock(engine, settings.tz)
    run_import(engine, ExcelPlanSource(path), settings, clock, actor="test")
    notify_ready(engine, MockMailProvider(engine, clock), settings, clock)
    yield engine
    engine.dispose()
    get_settings.cache_clear()
    st.cache_resource.clear()


def test_followups_tab_and_run_button(followup_engine):
    from cutover.db import Followup

    at = manager(PAGE).run()
    assert not at.exception
    steps = ladder_states(at)  # per-task timeline (ui/ladder_panel.py), task A is the only overdue one
    assert steps["Reminder 1"] == "Next" and steps["Reminder 2"] == "Pending"
    assert not any("due now" in m.value for m in at.markdown)

    _button(at, "Run follow-ups now").click().run()
    assert any("nothing due" in s.value for s in at.success)

    _button(at, "+1 hour").click().run()  # time travel past the 20-minute grace
    _button(at, "Run follow-ups now").click().run()
    assert not at.exception
    assert any("A reminder 1 (sent)" in s.value for s in at.success)
    steps = ladder_states(at)
    assert steps["Reminder 1"] == "Done" and steps["Reminder 2"] == "Next"
    with Session(followup_engine) as s:
        assert s.scalars(select(Followup)).one().outcome == "sent"
        ev = s.scalars(select(Event).where(Event.event_type == "followups_run_manual")).all()
    assert len(ev) == 2 and ev[-1].actor == "ui:Cutover Manager"


def test_controls_need_cutover_manager_and_admin_password(ui_engine):
    """Phase 9 H1: no write control without the Cutover Manager viewer AND the admin password."""
    labels = {"+15 min", "Pause agent", "Save status", "Run follow-ups now"}
    at = as_viewer(AppTest.from_file(PAGE, default_timeout=30), "Leadership", unlocked=True).run()
    assert not at.exception
    assert not labels & {b.label for b in at.button}
    assert any("Cutover Manager only" in c.value for c in at.caption)
    # Phase 10b: a Cutover Manager without the password is no viewer at all: page stops, no control
    at = as_viewer(AppTest.from_file(PAGE, default_timeout=30), "Cutover Manager").run()
    assert not at.exception
    assert not labels & {b.label for b in at.button} and not at.metric
    assert any("admin password" in i.value for i in at.sidebar.info)
    at = manager(PAGE).run()
    assert {"+15 min", "Pause agent"} <= {b.label for b in at.button}


def test_wrong_password_is_refused_and_audited(ui_engine):
    at = as_viewer(AppTest.from_file(PAGE, default_timeout=30), "Cutover Manager").run()
    pw = next(t for t in at.sidebar.text_input if "Admin password" in t.label)
    pw.input("wrong guess")
    at.sidebar.button[-1].click().run()
    assert any("Wrong password" in e.value for e in at.error)
    assert "+15 min" not in {b.label for b in at.button}
    with Session(ui_engine) as s:
        assert s.scalars(select(Event).where(Event.event_type == "ui_unlock_failed")).first() is not None
    pw = next(t for t in at.sidebar.text_input if "Admin password" in t.label)
    pw.input("test-admin-password")
    at.sidebar.button[-1].click().run()
    assert "+15 min" in {b.label for b in at.button}
