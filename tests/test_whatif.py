"""Phase 12 Part 3: delay what-if (Cutover Manager only, read-only, forecast on an in-memory copy)."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import streamlit as st
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from streamlit.testing.v1 import AppTest

from cutover.config import get_settings
from cutover.db import Event, Message, Notification, Task
from cutover.engine.access import AccessError, Principal, Role
from cutover.engine.forecast import ForecastInput
from cutover.engine.whatif import candidates, run_what_if, what_if

from chat_helpers import NOW, build, settings
from ui_helpers import as_viewer

TZ = ZoneInfo("Asia/Kolkata")
T0 = datetime(2026, 1, 10, 6, 0, tzinfo=TZ)
EARLY = T0 - timedelta(hours=1)  # before anything starts: every task is on time
CM = Principal(Role.CUTOVER_MANAGER)
PAGE = str(Path(__file__).resolve().parents[1] / "src" / "cutover" / "ui" / "views" / "dashboard.py")


def plan() -> list[ForecastInput]:
    """A(60) -> B(60) -> S(30); C(30) runs beside B with 30 min of slack before S."""
    return [ForecastInput("A", "Lock users", duration_min=60, planned_start=T0, sheet_row=1),
            ForecastInput("B", "Load data", predecessors=("A",), duration_min=60, sheet_row=2),
            ForecastInput("C", "Check interfaces", predecessors=("A",), duration_min=30, sheet_row=3),
            ForecastInput("S", "Sign-off", predecessors=("B", "C"), duration_min=30, sheet_row=4)]


def run(task_id: str, delay: int, inputs=None, **kw):  # noqa: ANN001, ANN003, ANN202
    return what_if(kw.pop("principal", CM), inputs or plan(), EARLY, task_id, delay,
                   cutover_start=kw.pop("cutover_start", None))


def test_delay_on_the_critical_path_moves_the_end() -> None:
    r = run("A", 30)
    assert r.on_critical_path and r.extra_end_min == 30 and r.absorbed_min == 0
    assert r.current_end == T0 + timedelta(minutes=150) and r.new_end == T0 + timedelta(minutes=180)
    assert {p.task_id: p.late_min for p in r.pushed_late} == {"A": 30, "B": 30, "C": 30, "S": 30}
    assert r.new_critical_path == ("A", "B", "S")


def test_delay_within_slack_is_absorbed() -> None:
    r = run("C", 20)
    assert not r.on_critical_path and r.extra_end_min == 0 and r.absorbed_min == 20
    assert r.new_end == r.current_end
    assert [p.task_id for p in r.pushed_late] == ["C"]  # only C itself passes its planned end
    assert r.new_critical_path == ("A", "B", "S")


def test_delay_beyond_slack_changes_the_critical_path() -> None:
    r = run("C", 50)
    assert r.extra_end_min == 20 and r.absorbed_min == 30
    assert r.new_critical_path == ("A", "C", "S")
    assert {p.task_id for p in r.pushed_late} == {"C", "S"}


@pytest.mark.parametrize("inputs,task,reason", [
    ([ForecastInput("A", status="Completed", duration_min=60, planned_start=T0)], "A", "already Completed"),
    ([ForecastInput("P", auto_summary=True, children=("A",)), ForecastInput("A", duration_min=60,
                                                                           planned_start=T0)], "P", "Auto summary"),
    ([ForecastInput("A", duration_min=60)], "A", "cannot be forecast"),  # no start, no CUTOVER_START
    ([ForecastInput("A", duration_min=60, planned_start=T0), ForecastInput("B", predecessors=("A",))], "B",
     "no duration"),
])
def test_cannot_forecast_is_reported_not_guessed(inputs, task: str, reason: str) -> None:  # noqa: ANN001
    r = run(task, 30, inputs)
    assert r.cannot_forecast and reason in r.cannot_forecast and r.new_end is None


@pytest.mark.parametrize("role", [Role.LEADERSHIP, Role.WORKSTREAM_LEAD, Role.ASSIGNEE])
def test_cutover_manager_only(role: Role) -> None:
    with pytest.raises(AccessError):
        run("A", 30, principal=Principal(role, email="a@example.com", stream="Finance"))


def test_bad_input_is_refused() -> None:
    with pytest.raises(ValueError):
        run("A", 0)
    with pytest.raises(KeyError):
        run("NOPE", 30)


def test_candidates_are_open_real_tasks() -> None:
    inputs = plan() + [ForecastInput("D", status="Completed", sheet_row=5),
                       ForecastInput("P", auto_summary=True, children=("A",), sheet_row=0)]
    assert [tid for tid, _ in candidates(inputs)] == ["A", "B", "C", "S"]


# --- DB: read-only ------------------------------------------------------------------------------


def _counts(engine) -> tuple:  # noqa: ANN001
    with Session(engine) as s:
        return tuple(s.scalar(select(func.count()).select_from(m)) for m in (Event, Message, Notification, Task)), \
            sorted((t.task_id, t.status, t.updated_utc) for t in s.scalars(select(Task)))


def test_run_what_if_writes_nothing_and_sends_nothing(tmp_path) -> None:  # noqa: ANN001
    engine, ro, clock, _ = build(tmp_path)
    before = _counts(engine)
    r = run_what_if(CM, ro, settings(), NOW, "B", 45)
    assert r.cannot_forecast is None and r.new_end is not None
    assert _counts(engine) == before
    with pytest.raises(AccessError):
        run_what_if(Principal(Role.LEADERSHIP), ro, settings(), NOW, "B", 45)
    engine.dispose()
    ro.dispose()


# --- dashboard section ----------------------------------------------------------------------------


@pytest.fixture
def ui(tmp_path, monkeypatch):
    engine, ro, _, _ = build(tmp_path)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'db.sqlite'}")
    get_settings.cache_clear()
    st.cache_resource.clear()
    yield engine
    engine.dispose()
    ro.dispose()
    get_settings.cache_clear()
    st.cache_resource.clear()


def test_dashboard_what_if_for_cutover_manager(ui) -> None:  # noqa: ANN001
    before = _counts(ui)
    at = as_viewer(AppTest.from_file(PAGE, default_timeout=30), "Cutover Manager", unlocked=True).run()
    assert not at.exception
    at.selectbox(key="whatif_task").select("B")
    at.radio(key="whatif_unit").set_value("hours")
    at.number_input(key="whatif_amount").set_value(2)
    at.button(key="whatif_run").click().run()
    assert not at.exception
    labels = {m.label: m.value for m in at.metric}
    assert "With +120 min" in labels and "Extra delay on cutover end" in labels
    assert _counts(ui) == before  # read-only


@pytest.mark.parametrize("role", ["Leadership", "Workstream Lead"])
def test_dashboard_what_if_hidden_for_other_roles(ui, role: str) -> None:  # noqa: ANN001
    at = as_viewer(AppTest.from_file(PAGE, default_timeout=30), role,
                   stream="Finance" if role == "Workstream Lead" else None).run()
    assert not at.exception
    assert "whatif_run" not in {b.key for b in at.button}
