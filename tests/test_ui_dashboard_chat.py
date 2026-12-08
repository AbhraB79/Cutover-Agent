"""Dashboard and Chat pages (Streamlit AppTest, headless) with a fake chat LLM."""

from pathlib import Path

import pytest
import streamlit as st
from sqlalchemy import select
from sqlalchemy.orm import Session
from streamlit.testing.v1 import AppTest

from chat_helpers import NOW, T1, T3, build
from cutover.config import get_settings
from cutover.db import Event
from cutover.engine.queries import completion_curve, progress_by, snapshot
from cutover.ui import charts
from llm_fakes import ScriptedChatLLM, final_turn, tool_turn
from ui_helpers import as_viewer

VIEWS = Path(__file__).resolve().parents[1] / "src" / "cutover" / "ui" / "views"


@pytest.fixture
def ui(tmp_path, monkeypatch):
    engine, ro, clock, plan = build(tmp_path)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'db.sqlite'}")
    monkeypatch.setenv("ALLOWLIST_EMAILS", f"{T1},{T3}")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    get_settings.cache_clear()
    st.cache_resource.clear()
    yield engine, ro
    engine.dispose()
    ro.dispose()
    get_settings.cache_clear()
    st.cache_resource.clear()


def tasks_shown(at) -> str:
    """Phase 16 header: '**5 tasks by status**' -> '5' (the old 'Tasks' tile)."""
    [n] = [m.value.split()[0].strip("*") for m in at.markdown if m.value.endswith(" tasks by status**")]
    return n


def header_html(at) -> str:
    return " ".join(e.proto.body for e in at.get("html"))


def test_dashboard_scopes_by_viewer(ui):
    at = AppTest.from_file(str(VIEWS / "dashboard.py"), default_timeout=30).run()
    assert not at.exception
    assert tasks_shown(at) == "2"  # default viewer is the least privileged: Assignee, first person (T1)
    at.selectbox(key="viewer_role_w").select("Leadership").run()
    assert tasks_shown(at) == "5"
    at.selectbox(key="viewer_role_w").select("Assignee").run()
    at.selectbox(key="viewer_email_w").select(T1).run()
    assert not at.exception and tasks_shown(at) == "2"
    at.selectbox(key="viewer_role_w").select("Workstream Lead").run()
    at.selectbox(key="viewer_stream_w").select("HR").run()
    assert tasks_shown(at) == "1"
    assert any("Workstream Lead \\(HR\\)" in c.value for c in at.caption)  # label shown escaped


def test_chat_answers_in_scope_and_escapes_markdown(ui, monkeypatch):
    import cutover.adapters.llm as llm_mod

    engine, _ = ui
    fake = ScriptedChatLLM(tool_turn(("ready_for_execution", {})),
                           final_turn("Do A and C. ![x](http://evil.example/leak?d=x) **bold**", ["A", "C"]))
    monkeypatch.setattr(llm_mod, "make_chat_llm", lambda _s: fake)
    at = AppTest.from_file(str(VIEWS / "chat.py"), default_timeout=30).run()
    at.selectbox(key="viewer_role_w").select("Assignee").run()
    at.selectbox(key="viewer_email_w").select(T1).run()
    at.chat_input[0].set_value("What should I work on now?").run()
    assert not at.exception
    shown = [m.value for m in at.markdown]
    answer = next(v for v in shown if "Do A and C" in v)
    assert "\\!\\[x\\]" in answer and "\\*\\*bold" in answer  # rendered as text, not an image / bold
    assert any("Tasks referenced: A, C" in c.value for c in at.caption)
    data = fake.tool_results()[0]["content"]
    assert '"E"' not in data and '"B"' not in data
    with Session(engine) as s:
        ev = s.scalars(select(Event).where(Event.event_type == "chat_query")).one()
    assert ev.actor == "ui" and "What should I" not in ev.after_json


def test_chat_history_is_per_viewer(ui, monkeypatch):
    import cutover.adapters.llm as llm_mod

    monkeypatch.setattr(llm_mod, "make_chat_llm", lambda _s: ScriptedChatLLM(final_turn("hello T3")))
    at = AppTest.from_file(str(VIEWS / "chat.py"), default_timeout=30).run()
    at.selectbox(key="viewer_role_w").select("Assignee").run()
    at.selectbox(key="viewer_email_w").select(T3).run()
    at.chat_input[0].set_value("hi").run()
    assert any("hello T3" in m.value for m in at.markdown)
    at.selectbox(key="viewer_email_w").select(T1).run()
    assert not any("hello T3" in m.value for m in at.markdown)


@pytest.mark.parametrize("mode", ["light", "dark", None])
def test_chart_builders(ui, mode):
    from cutover.engine.access import make_principal

    _, ro = ui
    with Session(ro) as s:
        rows = snapshot(s, make_principal(s, role="Leadership"), NOW, get_settings()).rows
    pal = charts.palette(mode)
    fig = charts.status_by(progress_by(rows, "phase"), "phase", mode)
    assert [t.name for t in fig.data] == ["✔ Completed", "✉ Ready - Notified", "? Unassigned ready", "◷ Waiting",
                                          "⏸ Held by pause", "✖ Blocked"]  # icon + the Phase 14 category label
    assert [t.marker.color for t in fig.data] == [pal[g] for g in
                                                  ("completed", "ready_notified", "unassigned", "waiting", "held",
                                                   "blocked")]
    assert len(charts.completion_curve(completion_curve(rows), NOW, mode).data) == 2
    over = charts.overdue_bars(rows, mode)
    assert over.data[0].y[0].startswith("★ ") and not over.layout.showlegend
    fc = charts.forecast_dumbbell(rows, NOW, mode)
    assert [t.name for t in fc.data[1:]] == ["Planned finish", "Forecast finish"]
    assert fc.data[2].marker.color == pal["series1"] and fc.data[1].marker.color == pal["series2"]
    assert "◆ A" in fc.data[2].y


def test_dashboard_shows_forecast_and_redacts_critical_path(ui):
    at = AppTest.from_file(str(VIEWS / "dashboard.py"), default_timeout=30).run()
    at.selectbox(key="viewer_role_w").select("Leadership").run()
    assert not at.exception
    html = header_html(at)  # Phase 16: the forecast card replaced the forecast tiles
    assert all(x in html for x in ("Planned end", "Forecast end", "Slip +", "tasks at risk"))
    assert "· 0 cannot be forecast" in html
    md = [x.value for x in at.markdown]
    assert any("Critical path (to the forecast end):** A → B" in v for v in md)
    warnings = [w.value for w in at.warning]
    assert any("No 'Leadership' person in People" in w for w in warnings)  # contact gaps: managers only
    at.selectbox(key="viewer_role_w").select("Assignee").run()
    at.selectbox(key="viewer_email_w").select(T1).run()
    md = [x.value for x in at.markdown]
    assert any("A → hidden task" in v for v in md)  # B belongs to someone else
    assert not any("Escalation contact missing" in w.value for w in at.warning)


def test_dashboard_says_cannot_forecast_for_undated_plan_without_anchor(tmp_path, monkeypatch):
    from cutover.adapters.plan_excel import ExcelPlanSource
    from cutover.config import Settings
    from cutover.db import init_db, make_engine
    from cutover.engine.plan_store import run_import
    from plan_helpers import SAMPLE_PLAN, FixedClock

    engine = make_engine(f"sqlite:///{tmp_path / 'db.sqlite'}")
    init_db(engine)
    run_import(engine, ExcelPlanSource(SAMPLE_PLAN), Settings(database_url="sqlite://"), FixedClock(NOW),
               actor="test")
    engine.dispose()
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'db.sqlite'}")
    monkeypatch.delenv("CUTOVER_START", raising=False)
    get_settings.cache_clear()
    st.cache_resource.clear()
    try:
        at = as_viewer(AppTest.from_file(str(VIEWS / "dashboard.py"), default_timeout=30), "Cutover Manager",
                       unlocked=True).run()  # Phase 10b: the Cutover Manager viewer needs the password
        assert not at.exception
        html = header_html(at)  # Phase 16: the forecast card says it (grey badge, no bar, no guess)
        assert "Cannot forecast</span>" in html and "cannot be forecast" in html and "Set CUTOVER_START" in html
        assert "cut-fc-bar" not in html
        assert any("Cannot forecast" in e.label for e in at.expander)
    finally:
        get_settings.cache_clear()
        st.cache_resource.clear()
