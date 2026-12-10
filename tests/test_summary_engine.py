"""Phase 12: Auto summary tasks complete from their children, in code, without any email."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from cutover.adapters.mail_mock import MockMailProvider
from cutover.config import Settings
from cutover.db import Event, Message, Notification, Task, init_db, make_engine
from cutover.engine import followups, overdue_chat
from cutover.engine.access import Principal, Role, visible_task_ids
from cutover.engine.forecast import ForecastInput, forecast
from cutover.engine.handlers import Action, ReplyIn, TaskSnap, decide
from cutover.engine.notifier import notify_ready
from cutover.engine.plan_store import run_import
from cutover.engine.queries import kpis, snapshot, task_table
from cutover.engine.readiness import evaluate
from cutover.engine.summary import (
    ACTOR,
    COMPLETE,
    HOLD,
    SummaryFacts,
    auto_summary_ids,
    decide_summaries,
    run_summaries,
)
from cutover.engine.task_repo import load_task_views, set_task_status
from cutover.engine.test_lab import start_new_cycle

from plan_helpers import SUMMARY_HEADERS, FixedClock, auto_parent_plan, write_plan
from cutover.adapters.plan_excel import make_plan_source

TZ = ZoneInfo("Asia/Kolkata")
T0 = datetime(2026, 1, 10, 6, 0, tzinfo=TZ)
CM = Principal(Role.CUTOVER_MANAGER)


# --- pure rule ------------------------------------------------------------------------------


def F(tid, status="Not Started", parent=None, mode="Manual", end=None, auto=False, row=0, q=False):  # noqa: ANN001, ANN201, N802
    return SummaryFacts(tid, status, parent, mode, q, end, auto, row)


def facts(*items: SummaryFacts) -> dict[str, SummaryFacts]:
    return {f.task_id: f for f in items}


def test_completes_when_all_children_done_with_latest_child_end() -> None:
    e1, e2 = datetime(2026, 1, 10, 1), datetime(2026, 1, 10, 3)
    acts = decide_summaries(facts(F("P", mode="Auto", row=1), F("A", "Completed", "P", end=e2, row=2),
                                  F("B", "Completed", "P", end=e1, row=3)))
    assert [(a.kind, a.task_id, a.children, a.actual_end) for a in acts] == [(COMPLETE, "P", ("A", "B"), e2)]


@pytest.mark.parametrize("parent", [F("P", mode="Auto"), F("P", "On Hold - Manager", mode="Auto"),
                                    F("P", mode="Auto", q=True), F("P", "Completed", mode="Auto"),
                                    F("P")])  # not done / held / quarantined / already done / Manual
def test_no_action(parent: SummaryFacts) -> None:
    child_status = "In Progress" if parent.status == "Not Started" and not parent.quarantined \
        and parent.completion_mode == "Auto" else "Completed"
    assert decide_summaries(facts(parent, F("A", child_status, "P"))) == []


def test_auto_without_children_is_not_a_summary() -> None:
    assert decide_summaries(facts(F("P", mode="Auto"))) == []


def test_nested_summaries_complete_bottom_up_in_one_pass() -> None:
    e = datetime(2026, 1, 10, 4)
    f = facts(F("OUT", mode="Auto", row=1), F("IN", mode="Auto", parent="OUT", row=2),
              F("A", "Completed", "IN", end=e, row=3), F("B", "Completed", "OUT", end=datetime(2026, 1, 10, 2), row=4))
    acts = decide_summaries(f)
    assert [(a.task_id, a.kind) for a in acts] == [("IN", COMPLETE), ("OUT", COMPLETE)]
    assert acts[1].actual_end == e  # the inner summary's end counts for the outer one


def test_reopened_child_holds_an_auto_completed_parent_only() -> None:
    auto_done = facts(F("P", "Completed", mode="Auto", auto=True), F("A", "In Progress", "P"))
    assert [(a.kind, a.reopened) for a in decide_summaries(auto_done)] == [(HOLD, ("A",))]
    by_hand = facts(F("P", "Completed", mode="Auto", auto=False), F("A", "In Progress", "P"))
    assert decide_summaries(by_hand) == []  # the Cutover Manager completed it: their word stands


# --- DB: generated plan with an Auto parent and 19 children ------------------------------------


@pytest.fixture
def plan_db(tmp_path: Path):
    rows = auto_parent_plan(19)
    rows[0]["Primary Email"] = "summary-owner@example.com"  # even with an address it is never emailed
    path = write_plan(tmp_path / "plan.xlsx", rows, headers=SUMMARY_HEADERS)
    settings = Settings(database_url=f"sqlite:///{tmp_path / 'db.sqlite'}", plan_path=str(path))
    engine = make_engine(settings.database_url)
    init_db(engine)
    clock = FixedClock(T0)
    report = run_import(engine, make_plan_source(settings), settings, clock, actor="test")
    assert report.ok and report.errors == []
    yield engine, settings, clock, make_plan_source(settings)
    engine.dispose()


def _complete(engine, clock, tid: str, minute: int) -> None:  # noqa: ANN001
    clock.dt = T0 + timedelta(minutes=minute)
    with Session(engine) as s, s.begin():
        set_task_status(s, tid, "Completed", "done", actor="manager", clock=clock, settings=Settings())


def _task(engine, tid: str) -> Task:  # noqa: ANN001
    with Session(engine, expire_on_commit=False) as s:
        return s.get(Task, tid)


def test_parent_auto_completes_once_after_the_19th_child(plan_db) -> None:  # noqa: ANN001
    engine, _, clock, _ = plan_db
    for i in range(1, 19):
        _complete(engine, clock, f"C{i:02d}", 30 * i)
    assert _task(engine, "P").status == "Not Started"
    _complete(engine, clock, "C19", 600)
    p = _task(engine, "P")
    assert p.status == "Completed" and p.percent_complete == 100.0
    assert p.actual_end_utc == (T0 + timedelta(minutes=600)).astimezone(ZoneInfo("UTC")).replace(tzinfo=None)
    with Session(engine) as s:
        evs = list(s.scalars(select(Event).where(Event.entity_id == "P", Event.actor == ACTOR)))
    assert len(evs) == 1 and json.loads(evs[0].after_json)["children"] == [f"C{i:02d}" for i in range(1, 20)]
    assert run_summaries(engine, clock) == []  # idempotent: the next tick changes nothing


def test_successor_released_and_summary_never_emailed(plan_db) -> None:  # noqa: ANN001
    engine, settings, clock, _ = plan_db
    mailer = MockMailProvider(engine, clock)
    for i in range(1, 20):
        _complete(engine, clock, f"C{i:02d}", 30 * i)
        notify_ready(engine, mailer, settings, clock)
    clock.dt = T0 + timedelta(days=2)  # far past every planned end
    notify_ready(engine, mailer, settings, clock)
    with Session(engine) as s:
        assert s.scalars(select(Message).where(Message.task_id == "P")).first() is None
        assert s.scalars(select(Notification).where(Notification.task_id == "P")).first() is None
        assert s.scalars(select(Notification).where(Notification.task_id == "S")).first() is not None


def test_summary_is_never_ready_overdue_or_followed_up(plan_db) -> None:  # noqa: ANN001
    engine, settings, _, _ = plan_db
    late = T0 + timedelta(days=3)
    with Session(engine) as s:
        views = load_task_views(s, TZ, settings)
        assert views["P"].auto_summary
        res = evaluate(views, late, paused=False)
        assert "P" not in {t.task_id for t in res.ready + res.unassigned_ready + res.held_by_pause}
        assert "P" not in {w.task_id for w in res.waiting} | {o.task_id for o in res.overdue}
        f = followups.load_facts(s, TZ, settings=settings)["P"]
        assert followups.ineligible_reason(f).startswith("Auto summary")
        cf = overdue_chat.load_chat_facts(s, TZ, settings)["P"]
        assert overdue_chat.ineligible_reason(cf).startswith("Auto summary")


def test_reopened_child_puts_parent_on_hold_with_reason(plan_db) -> None:  # noqa: ANN001
    engine, _, clock, _ = plan_db
    for i in range(1, 20):
        _complete(engine, clock, f"C{i:02d}", 30 * i)
    with Session(engine) as s, s.begin():
        set_task_status(s, "C07", "In Progress", "redo", actor="manager", clock=clock, settings=Settings())
    p = _task(engine, "P")
    assert p.status == "On Hold - Manager" and p.auto_completed_sim_utc is None
    with Session(engine) as s:
        ev = s.scalars(select(Event).where(Event.entity_id == "P").order_by(Event.id.desc())).first()
    assert ev.actor == ACTOR and "C07" in ev.reason and "Cutover Manager" in ev.reason
    _complete(engine, clock, "C07", 700)  # done again: still held until the Cutover Manager releases it
    assert _task(engine, "P").status == "On Hold - Manager"
    with Session(engine) as s, s.begin():
        set_task_status(s, "P", "Not Started", "release", actor="manager", clock=clock, settings=Settings())
    assert _task(engine, "P").status == "Completed"  # released: the rule applies again at once


def test_kpis_table_and_visibility(plan_db) -> None:  # noqa: ANN001
    engine, settings, clock, _ = plan_db
    for i in range(1, 13):
        _complete(engine, clock, f"C{i:02d}", 30 * i)
    with Session(engine) as s:
        snap = snapshot(s, CM, clock.now(), settings)
        assert kpis(snap.rows)["total"] == 20  # 19 children + S; the summary is not counted
        row = next(r for r in task_table(snap.rows, {}, TZ) if r["Task ID"] == "P")
        assert row["Status"] == "Summary (auto) · 12/19 done"
        assert "P" in visible_task_ids(s, Principal(Role.LEADERSHIP))
        assert "P" not in visible_task_ids(s, Principal(Role.ASSIGNEE, email="summary-owner@example.com"))
        assert "P" not in visible_task_ids(s, Principal(Role.WORKSTREAM_LEAD, stream="Finance"))
        assert "C01" in visible_task_ids(s, Principal(Role.WORKSTREAM_LEAD, stream="Finance"))


def test_auto_complete_writes_status_back_to_the_plan(plan_db) -> None:  # noqa: ANN001
    engine, settings, clock, source = plan_db
    with Session(engine) as s, s.begin():  # children completed without the summary step (e.g. by an import)
        for t in s.scalars(select(Task).where(Task.parent_id == "P")):
            t.status = "Completed"
    assert [a.task_id for a in run_summaries(engine, clock, source)] == ["P"]
    plan_rows = {r.get("task_id"): r.get("status") for r in source.load_tasks().rows}
    assert plan_rows["P"] == "Completed"


def test_new_test_cycle_resets_summary(plan_db) -> None:  # noqa: ANN001
    engine, _, clock, _ = plan_db
    for i in range(1, 20):
        _complete(engine, clock, f"C{i:02d}", 30 * i)
    with Session(engine) as s, s.begin():
        start_new_cycle(s, actor="test", sim_utc=datetime(2026, 1, 1))
    p = _task(engine, "P")
    assert p.status == "Not Started" and p.auto_completed_sim_utc is None
    with Session(engine) as s:
        assert auto_summary_ids(s) == {"P"}
    for i in range(1, 20):  # the next rehearsal completes it again
        _complete(engine, clock, f"C{i:02d}", 30 * i)
    assert _task(engine, "P").status == "Completed"


def test_reply_about_auto_summary_changes_nothing() -> None:
    snap = TaskSnap("P", "Data migration", "Not Started", "a@example.com", None, auto_summary=True)
    msg = ReplyIn(sender="a@example.com", subject="[CUT:P] done", body="DONE", tag_task_id="P")
    d = decide(msg, snap, Settings(allowlist_emails="a@example.com"), lambda: pytest.fail("LLM must not be asked"))
    assert d.action == Action.ESCALATE_UNMATCHED and "Auto summary" in d.reason


# --- forecast: no own duration, no double counting ------------------------------------------


def test_forecast_summary_spans_children_without_double_counting() -> None:
    inputs = [ForecastInput("P", status="Not Started", auto_summary=True, children=("A", "B"), sheet_row=1),
              ForecastInput("A", duration_min=60, planned_start=T0, sheet_row=2),
              ForecastInput("B", predecessors=("A",), duration_min=60, sheet_row=3),
              ForecastInput("S", predecessors=("P",), duration_min=30, sheet_row=4)]
    fc = forecast(inputs, T0 - timedelta(hours=1))
    p = fc.tasks["P"]
    assert (p.baseline_start, p.baseline_end) == (T0, T0 + timedelta(hours=2))
    assert fc.forecast_end == T0 + timedelta(minutes=150)  # 60 + 60 + 30: the summary adds nothing
    assert fc.critical_path == ("A", "B", "S")  # real work only; the walk passes through P
    assert p.on_critical_path and not p.at_risk and not p.overdue


def test_forecast_summary_cannot_forecast_when_a_child_cannot() -> None:
    inputs = [ForecastInput("P", auto_summary=True, children=("A",)), ForecastInput("A")]  # A: no duration
    fc = forecast(inputs, T0, cutover_start=T0)
    assert fc.tasks["P"].cannot_forecast.startswith("upstream cannot be forecast")


def test_agent_tick_runs_the_summary_step(plan_db) -> None:  # noqa: ANN001
    from cutover.agent.main import tick

    engine, settings, clock, source = plan_db
    with Session(engine) as s, s.begin():
        for t in s.scalars(select(Task).where(Task.parent_id == "P")):
            t.status = "Completed"
    tick(engine, clock, settings, 1, plan_source=source)
    assert _task(engine, "P").status == "Completed"
    with Session(engine) as s:
        assert s.scalars(select(Event).where(Event.event_type == "step_failed")).first() is None
