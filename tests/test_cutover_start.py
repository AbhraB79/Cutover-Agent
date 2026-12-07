"""Phase 11 Test lab - cutover start time: a DB runtime setting that overrides CUTOVER_START,
set by the agent from a control request, audited, and used by follow-ups, forecast and dashboard."""

import json
from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from cutover.adapters.plan_excel import ExcelPlanSource
from cutover.config import Settings
from cutover.db import Event, init_db, make_engine, to_naive_utc
from cutover.engine import control_requests as cr
from cutover.engine.access import Principal, Role
from cutover.engine.cutover_start import (
    SOURCE_ENV,
    SOURCE_LAB,
    SOURCE_NONE,
    effective_cutover_start,
    set_cutover_start,
)
from cutover.engine.followups import load_facts
from cutover.engine.plan_store import run_import
from cutover.engine.queries import snapshot
from cutover.engine.task_repo import compute_forecast
from cutover.engine.test_lab import HANDLERS
from plan_helpers import FixedClock, write_plan
from test_followup_runner import IST, T1, at

ENV_START = "2026-12-05T08:00"  # local TIMEZONE (Asia/Kolkata in tests)


def settings(**kw) -> Settings:
    kw.setdefault("cutover_start", ENV_START)
    return Settings(database_url="sqlite://", allowlist_emails=T1, **kw)


@pytest.fixture
def env(tmp_path):
    """An undated plan (like the sample): A (2h) then B (2h), anchored only by the cutover start."""
    plan = write_plan(tmp_path / "plan.xlsx", [
        {"Task ID": "A", "Task Name": "Open client", "Stream": "Basis", "Primary Email": T1, "Duration": "2h",
         "Status": "Not Started"},
        {"Task ID": "B", "Task Name": "Load data", "Stream": "Basis", "Primary Email": T1, "Duration": "2h",
         "Predecessors": "A", "Status": "Not Started"}])
    engine = make_engine(f"sqlite:///{tmp_path / 'db.sqlite'}")
    init_db(engine)
    clock = FixedClock(at(9))
    run_import(engine, ExcelPlanSource(plan), settings(), clock, actor="test")
    yield engine, clock
    engine.dispose()


def effective(engine, s_=None):
    with Session(engine) as s:
        return effective_cutover_start(s, s_ or settings())


def request(env, s_=None, **params):
    engine, clock = env
    params.setdefault("confirm", "START")
    cr.enqueue(engine, kind=cr.SET_CUTOVER_START, params=params, requested_by="ui:Cutover Manager", clock=clock)
    cr.run_pending(engine, s_ or settings(), clock, HANDLERS)
    return cr.request_views(engine)[0]


# --- effective value and source ----------------------------------------------------------------------


def test_sources_env_then_override_then_clear(env):
    engine, _ = env
    assert effective(engine, settings(cutover_start=None)) == (None, SOURCE_NONE)
    assert effective(engine) == (at(8), SOURCE_ENV)
    with Session(engine) as s, s.begin():
        set_cutover_start(s, settings(), at(12), actor="t", sim_utc=to_naive_utc(at(9)), reason="test")
    assert effective(engine) == (at(12), SOURCE_LAB)  # the override wins over CUTOVER_START
    assert effective(engine, settings(cutover_start=None)) == (at(12), SOURCE_LAB)
    with Session(engine) as s, s.begin():
        set_cutover_start(s, settings(), None, actor="t", sim_utc=to_naive_utc(at(9)), reason="test")
    assert effective(engine) == (at(8), SOURCE_ENV)  # cleared: back to the environment


def test_naive_values_are_rejected(env):
    engine, _ = env
    with pytest.raises(ValueError, match="timezone-aware"), Session(engine) as s:
        set_cutover_start(s, settings(), at(12).replace(tzinfo=None), actor="t", sim_utc=to_naive_utc(at(9)),
                          reason="test")


# --- the agent executes the Test lab request ----------------------------------------------------------


def test_at_sets_the_start_and_audits_before_and_after(env):
    engine, _ = env
    new_york = at(12).astimezone(__import__("zoneinfo").ZoneInfo("America/New_York"))
    view = request(env, mode="at", at=new_york.isoformat())
    assert view.state == "done", view.result
    assert effective(engine) == (at(12), SOURCE_LAB)
    with Session(engine) as s:
        ev = s.scalars(select(Event).where(Event.event_type == "cutover_start_set")).one()
    before, after = json.loads(ev.before_json), json.loads(ev.after_json)
    assert before["source"] == SOURCE_ENV and after["source"] == SOURCE_LAB
    assert after["value"].startswith("2026-12-05T12:00") and ev.actor == "agent (requested by ui:Cutover Manager)"


def test_now_plus_uses_the_simulated_clock_when_the_agent_runs(env):
    engine, clock = env
    clock.dt = at(15)  # simulated time moved on after the click; the agent's "now" counts
    assert request(env, mode="now_plus", minutes=30).state == "done"
    assert effective(engine)[0] == at(15, 30)


def test_clear_returns_to_cutover_start(env):
    engine, _ = env
    request(env, mode="now_plus", minutes=0)
    assert effective(engine)[1] == SOURCE_LAB
    assert request(env, mode="clear").state == "done"
    assert effective(engine) == (at(8), SOURCE_ENV)


def test_allowed_with_real_settings(env):
    real = settings().model_copy(update={"mail_provider": "imap_smtp", "dry_run": False})
    assert request(env, real, mode="now_plus", minutes=10).state == "done"


@pytest.mark.parametrize("params, match", [
    ({"confirm": "start", "mode": "clear"}, "confirmation"),
    ({"mode": "tomorrow"}, "mode must be"),
    ({"mode": "at", "at": "next week"}, "not a valid date"),
    ({"mode": "at", "at": "2026-12-05T12:00"}, "timezone offset"),
    ({"mode": "now_plus", "minutes": -5}, "whole number"),
    ({"mode": "now_plus", "minutes": 7 * 24 * 60 + 1}, "whole number"),
    ({"mode": "now_plus", "minutes": "30"}, "whole number"),
    ({"mode": "now_plus", "minutes": True}, "whole number"),
])
def test_bad_requests_are_refused_and_change_nothing(env, params, match):
    engine, _ = env
    view = request(env, **params)
    assert view.state == "refused" and match in view.result["reason"]
    assert effective(engine) == (at(8), SOURCE_ENV)
    with Session(engine) as s:
        assert s.scalars(select(Event).where(Event.event_type == "cutover_start_set")).all() == []


# --- the engine uses the effective start ----------------------------------------------------------------


def test_followups_forecast_and_dashboard_use_the_override(env):
    engine, clock = env
    with Session(engine) as s:
        assert load_facts(s, IST, ["A"], settings=settings())["A"].planned_end == at(10)  # CUTOVER_START 08:00
    request(env, mode="at", at=at(12).isoformat())
    with Session(engine) as s:
        assert load_facts(s, IST, ["A", "B"], settings=settings())["B"].planned_end == at(16)  # 12:00 + 2h + 2h
        fc = compute_forecast(s, at(9), settings())
        assert fc.planned_end == at(16)
        snap = snapshot(s, Principal(role=Role.CUTOVER_MANAGER), at(9), settings())
        assert snap.forecast.anchor == at(12)
        assert snap.by_id()["A"].planned_end == at(12) + timedelta(hours=2)


def test_without_any_start_nothing_is_derived(env):
    engine, _ = env
    with Session(engine) as s:
        facts = load_facts(s, IST, ["A"], settings=settings(cutover_start=None))["A"]
    assert facts.planned_end is None
