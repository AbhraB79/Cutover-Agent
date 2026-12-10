"""FR-11 forecast audit events: once on crossing the slip threshold, once on clearing,
never repeated by a second loop or a restart. Plus the DB-backed forecast itself."""

from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from cutover.adapters.mail_mock import MockMailProvider
from cutover.adapters.plan_excel import ExcelPlanSource
from cutover.agent.main import tick
from cutover.config import Settings
from cutover.db import Event, Task, init_db, make_engine
from cutover.engine.forecast_alert import check_forecast
from cutover.engine.plan_store import run_import
from cutover.engine.status import IN_PROGRESS
from cutover.engine.task_repo import compute_forecast, override_status
from plan_helpers import FixedClock, write_plan
from test_followup_runner import at


def settings(**kw) -> Settings:
    kw.setdefault("cutover_start", "2026-12-05T08:00")
    return Settings(database_url="sqlite://", **kw)


def row(task_id, preds=None, dur="1h", critical=None):
    return {"Task ID": task_id, "Task Name": f"Task {task_id}", "Stream": "Basis", "Duration": dur,
            "Predecessors": preds, "Critical (Y/N)": critical, "Status": "Not Started"}


@pytest.fixture
def env(tmp_path):
    path = write_plan(tmp_path / "plan.xlsx", [row("A"), row("B", "A", "2h"), row("C", "A", "30m", "Y")])
    engine = make_engine(f"sqlite:///{tmp_path / 'db.sqlite'}")
    init_db(engine)
    clock = FixedClock(at(7))
    run_import(engine, ExcelPlanSource(path), settings(), clock, actor="test")
    yield engine, clock, ExcelPlanSource(path), tmp_path
    engine.dispose()


def events(engine, kind=None):
    with Session(engine) as s:
        q = select(Event).where(Event.event_type.in_(["forecast_slip_detected", "forecast_slip_cleared"]))
        return [e.event_type for e in s.scalars(q.order_by(Event.id))]


def test_db_forecast_uses_plan_durations_and_cutover_start(env):
    engine, _, _, _ = env
    with Session(engine) as s:
        fc = compute_forecast(s, at(7), settings())
    assert fc.planned_end == at(11) and fc.slip_min == 0 and fc.critical_path == ("A", "B")
    assert fc.tasks["C"].critical and not fc.tasks["C"].on_critical_path  # plan flag only


def test_actual_start_recorded_by_override_drives_the_forecast(env):
    engine, clock, plan, _ = env
    clock.dt = at(8, 10)
    override_status(engine, plan, "A", IN_PROGRESS, "started on the bridge call", actor="manager", clock=clock, settings=settings())
    with Session(engine) as s:
        assert s.get(Task, "A").actual_start_utc is not None
        fc = compute_forecast(s, at(8, 30), settings())
    assert fc.tasks["A"].forecast_end == at(9, 10) and fc.slip_min == 10


def test_time_travel_detects_once_then_clears(env):
    engine, clock, plan, _ = env
    for when in (at(8), at(8, 29)):  # A not started yet: slip grows with the clock
        clock.dt = when
        assert check_forecast(engine, settings(), clock) is None
    clock.dt = at(8, 30)
    assert check_forecast(engine, settings(), clock) == "forecast_slip_detected"
    clock.dt = at(9, 30)
    assert check_forecast(engine, settings(), clock) is None  # still slipping: no repeat
    with Session(engine) as s:
        ev = s.scalars(select(Event).where(Event.event_type == "forecast_slip_detected")).one()
    assert ev.actor == "agent" and '"slip_min": 30' in ev.after_json and '"critical_path": ["A", "B"]' in ev.after_json
    assert "threshold 30 min" in ev.reason
    # a higher threshold (e.g. the Cutover Manager accepts the delay): slip is below it now
    assert check_forecast(engine, settings(forecast_slip_threshold_min=120), clock) == "forecast_slip_cleared"
    assert events(engine) == ["forecast_slip_detected", "forecast_slip_cleared"]


def test_restart_does_not_repeat_the_alert(env):
    engine, clock, _, tmp_path = env
    clock.dt = at(10)
    assert check_forecast(engine, settings(), clock) == "forecast_slip_detected"
    restarted = make_engine(f"sqlite:///{tmp_path / 'db.sqlite'}")
    try:
        assert check_forecast(restarted, settings(), clock) is None
    finally:
        restarted.dispose()
    assert events(engine) == ["forecast_slip_detected"]


def test_no_anchor_means_no_alert(env):
    engine, clock, _, _ = env
    clock.dt = at(23)
    assert check_forecast(engine, settings(cutover_start=""), clock) is None


def test_tick_runs_the_forecast_check(env):
    engine, clock, _, _ = env
    clock.dt = at(9)
    s = settings()
    tick(engine, clock, s, 1, mailer=MockMailProvider(engine, clock))
    assert events(engine) == ["forecast_slip_detected"]
    clock.dt = at(9) + timedelta(minutes=1)
    tick(engine, clock, s, 2, mailer=MockMailProvider(engine, clock))
    assert events(engine) == ["forecast_slip_detected"]
