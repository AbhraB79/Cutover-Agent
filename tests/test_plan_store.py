"""Persistence of an import: tasks, deps, people, report history and audit events."""

import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DatabaseError
from sqlalchemy.orm import Session

from cutover.adapters.plan_excel import ExcelPlanSource
from cutover.config import Settings
from cutover.db import Event, Person, PlanImport, SupportTeam, Task, TaskDep, init_db, make_engine
from cutover.engine.plan_store import latest_import, run_import
from plan_helpers import write_plan

IST = ZoneInfo("Asia/Kolkata")


class FixedClock:
    def __init__(self, dt: datetime) -> None:
        self.dt = dt

    def now(self) -> datetime:
        return self.dt


CLOCK = FixedClock(datetime(2026, 12, 1, 10, 0, tzinfo=IST))


@pytest.fixture
def engine(tmp_path):
    eng = make_engine(f"sqlite:///{tmp_path / 'db.sqlite'}")
    init_db(eng)
    yield eng
    eng.dispose()


def settings(**kw) -> Settings:
    return Settings(database_url="sqlite://", **kw)


def count(s, model) -> int:
    return s.scalar(select(func.count()).select_from(model))


def test_sample_import_persists(engine, sample_copy):
    report = run_import(engine, ExcelPlanSource(sample_copy), settings(), CLOCK, actor="test")
    assert report.ok
    with Session(engine) as s:
        assert count(s, Task) == 65
        assert count(s, TaskDep) == 54
        t = s.get(Task, "TS-LEG-003")
        assert t.section == "PRP- PNE Legacy Business Tasks"
        assert t.extra_teams == "Finance"
        assert t.duration_min == 30 and not t.quarantined and not t.removed
        assert count(s, PlanImport) == 1
        imp = latest_import(s)
        assert imp.ok and json.loads(imp.report_json)["counts"]["tasks"] == 65
        ev = s.scalars(select(Event).where(Event.event_type == "plan_imported")).one()
        assert ev.actor == "test" and json.loads(ev.after_json)["tasks"] == 65
        assert ev.sim_utc == datetime(2026, 12, 1, 4, 30)  # IST -> naive UTC
        assert s.scalar(select(func.count()).where(Event.event_type == "task_created")) == 65


def test_planned_times_stored_as_naive_utc(engine, tmp_path):
    path = write_plan(tmp_path / "p.xlsx", [
        {"Task ID": "T1", "Task Name": "One", "System Details": "S4", "Cutover Phase": "Tech",
         "Start Date": datetime(2026, 12, 5), "Start Time": "08:00", "Duration": "1h"},
    ])
    run_import(engine, ExcelPlanSource(path), settings(), CLOCK, actor="test")
    with Session(engine) as s:
        t = s.get(Task, "T1")
        assert t.planned_start_utc == datetime(2026, 12, 5, 2, 30)
        assert t.planned_end_utc == datetime(2026, 12, 5, 3, 30)


def test_reimport_keeps_runtime_status_and_updates_plan_fields(engine, tmp_path):
    rows = [
        {"Task ID": "A", "Task Name": "Alpha", "System Details": "S4", "Cutover Phase": "Tech", "Status": "Not Started"},
        {"Task ID": "B", "Task Name": "Beta", "System Details": "S4", "Cutover Phase": "Tech", "Predecessors": "A"},
    ]
    path = write_plan(tmp_path / "p.xlsx", rows)
    run_import(engine, ExcelPlanSource(path), settings(), CLOCK, actor="test")

    with Session(engine) as s:  # the agent later moves A forward
        s.get(Task, "A").status = "In Progress"
        s.commit()

    rows[0]["Task Name"] = "Alpha renamed"
    rows[0]["Status"] = "Not Started"  # stale value in Excel must not undo agent progress
    path = write_plan(tmp_path / "p.xlsx", rows[:1])  # B dropped from the plan
    report = run_import(engine, ExcelPlanSource(path), settings(), CLOCK, actor="test")

    with Session(engine) as s:
        a, b = s.get(Task, "A"), s.get(Task, "B")
        assert a.name == "Alpha renamed" and a.status == "In Progress"
        assert b.removed and count(s, TaskDep) == 0
        upd = s.scalars(select(Event).where(Event.event_type == "task_plan_updated", Event.entity_id == "A")).one()
        assert json.loads(upd.before_json) == {"name": "Alpha"}
        assert json.loads(upd.after_json) == {"name": "Alpha renamed"}
        assert s.scalars(select(Event).where(Event.event_type == "task_removed")).one().entity_id == "B"
    assert "task_removed_from_plan" in [w.code for w in report.warnings]

    # B comes back -> restored
    path = write_plan(tmp_path / "p.xlsx", rows)
    run_import(engine, ExcelPlanSource(path), settings(), CLOCK, actor="test")
    with Session(engine) as s:
        assert not s.get(Task, "B").removed and count(s, TaskDep) == 1


def test_identical_reimport_writes_no_task_events(engine, sample_copy):
    run_import(engine, ExcelPlanSource(sample_copy), settings(), CLOCK, actor="test")
    run_import(engine, ExcelPlanSource(sample_copy), settings(), CLOCK, actor="test")
    with Session(engine) as s:
        types = [e for (e,) in s.execute(select(Event.event_type))]
    assert types.count("task_created") == 65
    assert "task_plan_updated" not in types
    assert types.count("plan_imported") == 2


def test_quarantine_persisted(engine, tmp_path):
    path = write_plan(tmp_path / "p.xlsx", [
        {"Task ID": "A", "Task Name": "Alpha", "System Details": "S4", "Cutover Phase": "Tech", "Predecessors": "GHOST"},
        {"Task ID": "B", "Task Name": "Beta", "System Details": "S4", "Cutover Phase": "Tech", "Predecessors": "A"},
    ])
    report = run_import(engine, ExcelPlanSource(path), settings(), CLOCK, actor="test")
    assert report.ok
    with Session(engine) as s:
        assert s.get(Task, "A").quarantined and "GHOST" in s.get(Task, "A").quarantine_reason
        assert s.get(Task, "B").quarantined


def test_strict_failure_persists_nothing_but_records_attempt(engine, tmp_path):
    path = write_plan(tmp_path / "p.xlsx", [
        {"Task ID": "A", "Task Name": "Alpha", "System Details": "S4", "Cutover Phase": "Tech", "Predecessors": "GHOST"},
    ])
    report = run_import(engine, ExcelPlanSource(path), settings(import_strict=True), CLOCK, actor="test")
    assert not report.ok
    with Session(engine) as s:
        assert count(s, Task) == 0
        assert not latest_import(s).ok and latest_import(s).strict
        assert s.scalars(select(Event.event_type)).one() == "plan_import_failed"


def test_people_and_support_teams_replaced(engine, tmp_path):
    row = {"Task ID": "A", "Task Name": "Alpha", "System Details": "S4", "Cutover Phase": "Tech"}
    path = write_plan(tmp_path / "p.xlsx", [row], people=[{"email": "x@example.com", "name": "X"}, {"email": "y@example.com", "name": "Y"}],
                      support_teams=[{"key": "basis", "email": "basis@example.com"}])
    run_import(engine, ExcelPlanSource(path), settings(), CLOCK, actor="test")
    path = write_plan(tmp_path / "p.xlsx", [row], people=[{"email": "y@example.com", "name": "Y2"}], support_teams=[])
    run_import(engine, ExcelPlanSource(path), settings(), CLOCK, actor="test")
    with Session(engine) as s:
        assert [p.email for p in s.scalars(select(Person))] == ["y@example.com"]
        assert s.get(Person, "y@example.com").name == "Y2"
        assert count(s, SupportTeam) == 0


def test_events_table_is_append_only(engine, sample_copy):
    run_import(engine, ExcelPlanSource(sample_copy), settings(), CLOCK, actor="test")
    with engine.begin() as conn, pytest.raises(DatabaseError):
        conn.execute(text("UPDATE events SET actor='evil'"))
    with engine.begin() as conn, pytest.raises(DatabaseError):
        conn.execute(text("DELETE FROM events"))


def test_import_strict_setting_default_false():
    assert Settings().import_strict is False
