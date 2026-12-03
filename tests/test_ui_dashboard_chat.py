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
from cutover.engine.queries import completion_curve, ladder_counts, progress_by, snapshot
from cutover.ui import charts
from llm_fakes import ScriptedChatLLM, final_turn, tool_turn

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


def metrics(at):
    return {m.label: m.value for m in at.metric}


def test_dashboard_scopes_by_viewer(ui):
    at = AppTest.from_file(str(VIEWS / "dashboard.py"), default_timeout=30).run()
    assert not at.exception
    assert metrics(at)["Tasks"] == "2"  # default viewer is the least privileged: Assignee, first person (T1)
    at.selectbox(key="viewer_role_w").select("Leadership").run()
    assert metrics(at)["Tasks"] == "5"
    at.selectbox(key="viewer_role_w").select("Assignee").run()
    at.selectbox(key="viewer_email_w").select(T1).run()
    assert not at.exception and metrics(at)["Tasks"] == "2"
    at.selectbox(key="viewer_role_w").select("Workstream Lead").run()
    at.selectbox(key="viewer_stream_w").select("HR").run()
    assert metrics(at)["Tasks"] == "1"
    assert any("Workstream Lead \\(HR\\)" in c.value for c in at.caption)  # label shown escaped


def test_chat_answers_in_scope_and_escapes_markdown(ui, monkeypatch):
    import cutover.adapters.llm as llm_mod

    engine, _ = ui
    fake = ScriptedChatLLM(tool_turn(("ready_for_execution", {})),
                           final_turn("Do A and C. ![x](http://evil.example/leak?d=E) **bold**", ["A", "C"]))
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
    assert [t.name for t in fig.data] == ["Completed", "In Progress", "Ready", "Waiting", "On Hold", "Blocked"]
    assert [t.marker.color for t in fig.data] == [pal[g] for g in
                                                  ("completed", "in_progress", "ready", "waiting", "on_hold", "blocked")]
    assert len(charts.completion_curve(completion_curve(rows), NOW, mode).data) == 2
    over = charts.overdue_bars(rows, mode)
    assert over.data[0].y[0].startswith("★ ") and not over.layout.showlegend
    assert len(charts.ladder_bars(ladder_counts(rows), mode).data[0].x) == 7
