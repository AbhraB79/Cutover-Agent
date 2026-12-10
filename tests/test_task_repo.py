"""DB glue for readiness: loading task views, Cutover Manager status override, pause flag."""

import json
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DatabaseError
from sqlalchemy.orm import Session

from cutover.adapters.plan_excel import ExcelPlanSource
from cutover.config import Settings
from cutover.db import Event, Task, init_db, is_paused, make_engine, set_paused
from cutover.engine.plan_store import run_import
from cutover.engine.readiness import evaluate
from cutover.engine.status import BLOCKED, COMPLETED
from cutover.engine.task_repo import load_task_views, set_task_status
from plan_helpers import write_plan

IST = ZoneInfo("Asia/Kolkata")
NOW = datetime(2026, 12, 5, 10, 0, tzinfo=IST)


class FixedClock:
    def __init__(self, dt: datetime) -> None:
        self.dt = dt

    def now(self) -> datetime:
        return self.dt


CLOCK = FixedClock(NOW)


@pytest.fixture
def engine(tmp_path):
    eng = make_engine(f"sqlite:///{tmp_path / 'db.sqlite'}")
    init_db(eng)
    yield eng
    eng.dispose()


@pytest.fixture
def sample_engine(engine, sample_copy):
    run_import(engine, ExcelPlanSource(sample_copy), Settings(database_url="sqlite://"), CLOCK, actor="test")
    return engine


def views(engine):
    with Session(engine) as s:
        return load_task_views(s, IST, Settings(database_url="sqlite://"))


# --- loading + evaluating the sample ------------------------------------------


def test_sample_views_and_readiness(sample_engine):
    v = views(sample_engine)
    assert len(v) == 65
    assert v["TS-LEG-024"].predecessors == ("TS-Basis-002", "TS-LEG-020", "TS-Basis-003", "TS-Basis-004")
    r = evaluate(v, NOW, paused=False)
    assert r.ready == []  # nobody has a primary email in the sample
    unassigned = {t.task_id for t in r.unassigned_ready}
    assert {"TS-PM-001", "TS-PM-002", "TS-LEG-001", "TS-Basis-002", "TS-LEG-020"} <= unassigned
    assert "TS-ABAP-003" not in unassigned
    w = {x.task_id: x for x in r.waiting}
    assert [b.task_id for b in w["TS-ABAP-003"].blockers] == ["TS-Basis-001", "TS-ABAP-002"]
    assert [b.task_id for b in w["TS-LEG-024"].blockers] == ["TS-Basis-002", "TS-LEG-020", "TS-Basis-003", "TS-Basis-004"]
    # every Not Started task is in exactly one bucket
    assert len(unassigned) + len(w) == 65


def test_views_convert_times_and_skip_removed(engine, tmp_path):
    path = write_plan(tmp_path / "p.xlsx", [
        {"Task ID": "A", "Task Name": "Alpha", "System Details": "S4", "Cutover Phase": "Tech",
         "Start Date": datetime(2026, 12, 5), "Start Time": "08:00", "Duration": "1h", "Primary Email": "a@example.com"},
        {"Task ID": "B", "Task Name": "Beta", "System Details": "S4", "Cutover Phase": "Tech"},
    ])
    s = Settings(database_url="sqlite://")
    run_import(engine, ExcelPlanSource(path), s, CLOCK, actor="test")
    a = views(engine)["A"]
    assert a.planned_start == datetime(2026, 12, 5, 8, 0, tzinfo=IST)
    assert a.planned_end == datetime(2026, 12, 5, 9, 0, tzinfo=IST)
    assert a.planned_start.utcoffset() is not None and a.primary_email == "a@example.com"
    write_plan(tmp_path / "p.xlsx", [{"Task ID": "A", "Task Name": "Alpha", "System Details": "S4", "Cutover Phase": "Tech"}])
    run_import(engine, ExcelPlanSource(path), s, CLOCK, actor="test")
    assert set(views(engine)) == {"A"}


# --- status override ----------------------------------------------------------


def test_override_completed_releases_successors(sample_engine):
    with Session(sample_engine) as s, s.begin():
        rel = set_task_status(s, "TS-PM-002", COMPLETED, "done per call", actor="manager", clock=CLOCK, settings=Settings(database_url="sqlite://"))
    released = [t.task_id for t in rel.ready + rel.unassigned_ready]
    assert released == ["TS-LOG-001", "TS-ABAP-001"]
    with Session(sample_engine) as s:
        assert s.get(Task, "TS-PM-002").status == COMPLETED
        ev = s.scalars(select(Event).where(Event.event_type == "task_status_override")).one()
        assert ev.actor == "manager" and ev.entity_id == "TS-PM-002" and ev.reason == "done per call"
        assert json.loads(ev.before_json) == {"status": "Not Started", "percent_complete": None,
                                              "followup_episode": 0}
        assert json.loads(ev.after_json) == {"status": COMPLETED, "percent_complete": 100.0,
                                             "followup_episode": 1, "actual_end_utc": "2026-12-05T04:30:00"}
        assert ev.sim_utc == datetime(2026, 12, 5, 4, 30)


def test_override_non_completed_releases_nothing(sample_engine):
    with Session(sample_engine) as s, s.begin():
        rel = set_task_status(s, "TS-PM-002", BLOCKED, "interface down", actor="manager", clock=CLOCK, settings=Settings(database_url="sqlite://"))
    assert rel.ready == [] and rel.unassigned_ready == []


def test_override_accepts_case_variant(sample_engine):
    with Session(sample_engine) as s, s.begin():
        set_task_status(s, "TS-PM-002", "completed", "ok", actor="m", clock=CLOCK, settings=Settings(database_url="sqlite://"))
    with Session(sample_engine) as s:
        assert s.get(Task, "TS-PM-002").status == COMPLETED


@pytest.mark.parametrize(
    ("task_id", "status", "reason", "exc"),
    [("TS-PM-002", "Finished", "x", ValueError), ("TS-PM-002", COMPLETED, "  ", ValueError),
     ("NOPE", COMPLETED, "x", KeyError)],
)
def test_override_rejects_bad_input(sample_engine, task_id, status, reason, exc):
    with Session(sample_engine) as s, pytest.raises(exc):
        set_task_status(s, task_id, status, reason, actor="m", clock=CLOCK, settings=Settings(database_url="sqlite://"))


def test_override_same_status_is_noop(sample_engine):
    with Session(sample_engine) as s, s.begin():
        set_task_status(s, "TS-PM-002", "Not Started", "no change", actor="m", clock=CLOCK, settings=Settings(database_url="sqlite://"))
    with Session(sample_engine) as s:
        assert s.scalars(select(Event).where(Event.event_type == "task_status_override")).first() is None


# --- pause flag ---------------------------------------------------------------


def test_pause_flag_default_off_and_audited(engine):
    sim = datetime(2026, 12, 5, 4, 30)
    with Session(engine) as s:
        assert is_paused(s) is False
    with Session(engine) as s, s.begin():
        set_paused(s, True, actor="manager", reason="incident", sim_utc=sim)
    with Session(engine) as s:
        assert is_paused(s) is True
    with Session(engine) as s, s.begin():
        set_paused(s, True, actor="manager", reason="again", sim_utc=sim)  # no change -> no event
        set_paused(s, False, actor="manager", reason="resolved", sim_utc=sim)
    with Session(engine) as s:
        assert is_paused(s) is False
        types = [e.event_type for e in s.scalars(select(Event).order_by(Event.id))]
        assert types == ["pause_on", "pause_off"]
        assert s.scalars(select(Event)).first().reason == "incident"


def test_pause_requires_reason(engine):
    with Session(engine) as s, pytest.raises(ValueError):
        set_paused(s, True, actor="m", reason="", sim_utc=datetime.now(UTC).replace(tzinfo=None))


def test_events_still_append_only(sample_engine):
    with Session(sample_engine) as s, s.begin():
        set_task_status(s, "TS-PM-002", COMPLETED, "x", actor="m", clock=CLOCK, settings=Settings(database_url="sqlite://"))
    with sample_engine.begin() as conn, pytest.raises(DatabaseError):
        conn.execute(text("DELETE FROM events WHERE event_type='task_status_override'"))


# --- FR-09 override: follow-up episode, completion fields, plan write ----------------


def test_override_starts_new_followup_episode(sample_engine):
    from cutover.engine.status import IN_PROGRESS

    with Session(sample_engine) as s, s.begin():
        set_task_status(s, "TS-PM-002", IN_PROGRESS, "manager checked", actor="m", clock=CLOCK, settings=Settings(database_url="sqlite://"))
        set_task_status(s, "TS-PM-002", BLOCKED, "interface down", actor="m", clock=CLOCK, settings=Settings(database_url="sqlite://"))
    with Session(sample_engine) as s:
        t = s.get(Task, "TS-PM-002")
        assert t.followup_episode == 2 and t.percent_complete is None and t.actual_end_utc is None


def test_override_completed_sets_percent_and_actual_end(sample_engine):
    with Session(sample_engine) as s, s.begin():
        set_task_status(s, "TS-PM-002", COMPLETED, "done", actor="m", clock=CLOCK, settings=Settings(database_url="sqlite://"))
    with Session(sample_engine) as s:
        t = s.get(Task, "TS-PM-002")
        assert t.percent_complete == 100.0 and t.actual_end_utc == datetime(2026, 12, 5, 4, 30)


def test_override_status_writes_plan(sample_engine, sample_copy):
    from cutover.engine.task_repo import override_status

    plan = ExcelPlanSource(sample_copy)
    rel, err = override_status(sample_engine, plan, "TS-PM-002", COMPLETED, "done per call", actor="m", clock=CLOCK, settings=Settings(database_url="sqlite://"))
    assert err is None and [t.task_id for t in rel.ready + rel.unassigned_ready] == ["TS-LOG-001", "TS-ABAP-001"]
    row = next(r for r in plan.load_tasks().rows if r.get("task_id") == "TS-PM-002")
    assert row.get("status") == COMPLETED and row.get("percent_complete") == 100
    with Session(sample_engine) as s:
        assert s.scalars(select(Event).where(Event.event_type == "plan_updated")).one().actor == "m"
    # same status again: no event, no plan write
    override_status(sample_engine, plan, "TS-PM-002", COMPLETED, "again", actor="m", clock=CLOCK, settings=Settings(database_url="sqlite://"))
    with Session(sample_engine) as s:
        assert len(s.scalars(select(Event).where(Event.event_type == "plan_updated")).all()) == 1


def test_override_status_plan_failure_is_audited(sample_engine):
    from cutover.engine.task_repo import override_status

    class BrokenPlan:
        def update_task(self, task_id, fields):
            raise PermissionError("plan.xlsx is open in Excel")

    _, err = override_status(sample_engine, BrokenPlan(), "TS-PM-002", BLOCKED, "x", actor="m", clock=CLOCK, settings=Settings(database_url="sqlite://"))
    assert "PermissionError" in err
    with Session(sample_engine) as s:
        assert s.get(Task, "TS-PM-002").status == BLOCKED  # DB is the source of truth
        assert s.scalars(select(Event).where(Event.event_type == "plan_update_failed")).one().actor == "m"
