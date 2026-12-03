"""Phase 9 M4: the agent re-imports the plan when the Excel file changes."""

import os
import time

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from cutover.adapters.plan_excel import ExcelPlanSource
from cutover.config import Settings
from cutover.db import Event, Task, init_db, make_engine
from cutover.engine.plan_sync import sync_task_to_plan
from cutover.engine.plan_watch import STABLE_SECONDS, check_plan_file
from plan_helpers import FixedClock, write_plan
from test_followup_runner import at


def settings(**kw):
    return Settings(database_url="sqlite://", **kw)


def row(tid, name="x"):
    return {"Task ID": tid, "Task Name": name, "Stream": "Basis", "Duration": "1h", "Status": "Not Started"}


def age(path, seconds=60):
    t = time.time() - seconds
    os.utime(path, (t, t))


@pytest.fixture
def env(tmp_path):
    path = write_plan(tmp_path / "plan.xlsx", [row("A")])
    age(path)
    engine = make_engine(f"sqlite:///{tmp_path / 'db.sqlite'}")
    init_db(engine)
    yield engine, FixedClock(at(8)), path
    engine.dispose()


def tasks(engine):
    with Session(engine) as s:
        return sorted(t.task_id for t in s.scalars(select(Task).where(Task.removed.is_(False))))


def events(engine, etype):
    with Session(engine) as s:
        return s.scalars(select(Event).where(Event.event_type == etype)).all()


def test_first_sight_imports_then_unchanged_does_nothing(env):
    engine, clock, path = env
    assert check_plan_file(engine, settings(), clock, path) == "imported" and tasks(engine) == ["A"]
    assert check_plan_file(engine, settings(), clock, path) is None
    assert len(events(engine, "plan_reloaded")) == 1


def test_changed_file_is_reimported_once_it_is_stable(env):
    engine, clock, path = env
    check_plan_file(engine, settings(), clock, path)
    write_plan(path, [row("A"), row("B")])  # mtime = now: still being written
    assert check_plan_file(engine, settings(), clock, path) is None and tasks(engine) == ["A"]
    assert check_plan_file(engine, settings(), clock, path, now_real=time.time() + STABLE_SECONDS + 1) == "imported"
    assert tasks(engine) == ["A", "B"]


def test_unreadable_file_fails_once_keeps_old_plan_then_recovers(env):
    engine, clock, path = env
    check_plan_file(engine, settings(), clock, path)
    path.write_bytes(b"this is not a workbook")
    age(path)
    assert check_plan_file(engine, settings(), clock, path) == "failed"
    assert check_plan_file(engine, settings(), clock, path) is None  # once per file version
    [ev] = events(engine, "plan_reload_failed")
    assert ev.actor == "agent:plan_reload" and tasks(engine) == ["A"]
    write_plan(path, [row("A"), row("C")])
    age(path)
    assert check_plan_file(engine, settings(), clock, path) == "imported" and tasks(engine) == ["A", "C"]


def test_own_status_write_back_does_not_trigger_a_reimport(env):
    engine, clock, path = env
    check_plan_file(engine, settings(), clock, path)
    with Session(engine) as s, s.begin():
        s.get(Task, "A").status = "Completed"
    assert sync_task_to_plan(engine, ExcelPlanSource(path), "A", clock, actor="agent") is None
    age(path)
    assert check_plan_file(engine, settings(), clock, path) is None
    assert len(events(engine, "plan_reloaded")) == 1


def test_missing_file_is_ignored(env, tmp_path):
    engine, clock, _ = env
    assert check_plan_file(engine, settings(), clock, tmp_path / "nope.xlsx") is None


def test_tick_reloads_the_plan(env):
    from cutover.agent.main import tick

    engine, clock, path = env
    tick(engine, clock, settings(), 1, plan_source=ExcelPlanSource(path))
    assert tasks(engine) == ["A"]
