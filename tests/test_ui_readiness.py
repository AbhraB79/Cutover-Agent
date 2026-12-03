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
    at = AppTest.from_file(PAGE, default_timeout=30).run()
    assert not at.exception
    m = _metrics(at)
    assert m["Ready"] == "0" and m["Global pause"] == "off"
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
    at.button[-1].click().run()  # form submit
    assert not at.exception
    assert any("Released successors: TS-LOG-001, TS-ABAP-001" in s.value for s in at.success)
    with Session(ui_engine) as s:
        assert s.get(Task, "TS-PM-002").status == "Completed"
        types = [e for (e,) in s.execute(select(Event.event_type))]
    assert {"clock_advanced", "pause_on", "pause_off", "task_status_override"} <= set(types)
