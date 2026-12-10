"""fix-no-release-before-cutover-start: no task is released (first email) before the effective cutover start.

The gate sits at THE release decision (readiness.gate_reasons, read by readiness_reasons() and by
categories.classify()), so reminders, the follow-up ladder, escalation and Teams posts (all of which need
a task that was already released) follow automatically. Driven through the real agent tick().

Plan (CUTOVER_START 2026-12-05 08:00 Asia/Kolkata unless a test changes it):
  I01..I10  independent, undated, 1 h       (I09 and I10 are children of the Auto summary S01)
  D01       after I01, undated
  E01       dated 06:00-06:30: planned start and end BEFORE the cutover start
  X01       dated 10:00: planned start LATER than the cutover start
  S01       Auto summary of I09, I10 (never emailed, not counted)
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from cutover.adapters.chat_mock import MockChatProvider
from cutover.adapters.mail_mock import MockMailProvider
from cutover.adapters.plan_excel import make_plan_source
from cutover.agent.main import tick
from cutover.clock import SimulatedClock
from cutover.db import ChatPost, Message, MockChat, Notification, Task, init_db, make_engine, set_paused, to_naive_utc
from cutover.engine import control_requests as cr
from cutover.engine import followups
from cutover.engine.access import make_principal
from cutover.engine.categories import Category, classify
from cutover.engine.notifier import KIND_READY, notify_ready
from cutover.engine.plan_store import run_import
from cutover.engine.queries import kpis, snapshot, work_rows
from cutover.engine.readiness import CUTOVER_START_NOT_REACHED, evaluate
from cutover.engine.status import NOT_STARTED, READY_NOTIFIED
from cutover.engine.task_repo import load_task_views, override_status, release_gates
from cutover.engine.test_lab import START_CONFIRM
from plan_helpers import SUMMARY_HEADERS, FixedClock, write_plan
from test_followup_runner import IST, T1, T2, at, settings

INDEPENDENT = [f"I{i:02d}" for i in range(1, 11)]


def _r(tid, email=T1, *, preds=None, start=None, dur="1h", parent=None, mode=None):
    r = {"Task ID": tid, "Task Name": f"Task {tid}", "System Details": "S4", "Cutover Phase": "Tech Cutover",
         "Stream": "Basis", "Primary Email": email, "Backup Email": T2 if email == T1 else None,
         "Assigned To": "Asha" if email else None, "Predecessors": preds, "Duration": dur, "Status": "Not Started",
         "Parent Task ID": parent, "Completion Mode": mode}
    if start is not None:
        r.update({"Start Date": datetime(2026, 12, 5), "Start Time": start})
    return r


def gate_settings(**kw):
    kw.setdefault("cutover_start", "2026-12-05 08:00")
    kw.setdefault("teams_chat_overdue_min", 1)  # a Teams chat would be due 1 min after a planned end
    return settings(**kw)


def build(tmp_path, st, clock=None):
    rows = [_r(t, T1 if i % 2 else T2, parent="S01" if t in ("I09", "I10") else None)
            for i, t in enumerate(INDEPENDENT)]
    rows += [_r("D01", T2, preds="I01"), _r("E01", T1, start="06:00", dur="0.5h"), _r("X01", T1, start="10:00"),
             _r("S01", None, mode="Auto", dur=None)]
    path = write_plan(tmp_path / "plan.xlsx", rows, headers=SUMMARY_HEADERS)
    engine = make_engine(f"sqlite:///{tmp_path / 'db.sqlite'}")
    init_db(engine)
    clock = clock or FixedClock(at(6))
    report = run_import(engine, make_plan_source(st, path), st, clock, actor="test")
    assert report.ok, report.errors
    return engine, clock


@pytest.fixture
def env(tmp_path):
    st = gate_settings()
    engine, clock = build(tmp_path, st)
    yield engine, clock, st
    engine.dispose()


_loop = iter(range(1, 10_000))


def agent(engine, clock, st, when=None):
    """One real agent tick (control requests, follow-ups, Teams chats, notify_ready, digest)."""
    if when is not None:
        clock.dt = when
    tick(engine, clock, st, next(_loop), mailer=MockMailProvider(engine, clock), chat=MockChatProvider(engine, clock))


def counts(engine) -> dict:
    """Release traffic only: ready notifications and emails to the assignees, Teams chats and posts (the FR-13
    digest to the Cutover Manager is not a release and keeps its own schedule)."""
    with Session(engine) as s:
        return {"notifications": s.scalar(select(func.count()).select_from(Notification)
                                          .where(Notification.kind == KIND_READY)),
                "emails_to_assignees": s.scalar(select(func.count()).select_from(Message).where(
                    Message.direction == "out", Message.to_addr.in_((T1, T2)))),
                "teams_posts": s.scalar(select(func.count()).select_from(ChatPost)),
                "teams_chats": s.scalar(select(func.count()).select_from(MockChat))}


def notified(engine) -> list[str]:
    with Session(engine) as s:
        return sorted(s.scalars(select(Notification.task_id).where(Notification.kind == KIND_READY)))


def statuses(engine) -> dict[str, str]:
    with Session(engine) as s:
        return {t.task_id: t.status for t in s.scalars(select(Task))}


def set_start(engine, clock, st, **params):
    """The Test lab path: enqueue a request; the agent runs it first thing in its next tick."""
    cr.enqueue(engine, kind=cr.SET_CUTOVER_START, params={"confirm": START_CONFIRM, **params},
               requested_by="test-manager", clock=clock)


EXPECTED_AT_START = sorted([*INDEPENDENT, "E01"])  # D01 waits on I01; X01 waits for 10:00; S01 never


# --- before the start: nothing at all -------------------------------------------------------------------------


def test_before_the_start_nothing_is_released_emailed_or_posted(env):
    engine, clock, st = env
    for when in (at(6), at(6, 45), at(7, 30), at(7, 59)):  # E01's planned end 06:30 passes: still nothing
        agent(engine, clock, st, when)
    assert counts(engine) == {"notifications": 0, "emails_to_assignees": 0, "teams_posts": 0, "teams_chats": 0}
    assert set(statuses(engine).values()) == {NOT_STARTED}


def test_exactly_at_the_start_the_independent_tasks_are_released_once(env):
    engine, clock, st = env
    agent(engine, clock, st, at(7, 59))
    agent(engine, clock, st, at(8))
    assert notified(engine) == EXPECTED_AT_START
    assert counts(engine)["emails_to_assignees"] == len(EXPECTED_AT_START)
    st_now = statuses(engine)
    assert {t for t, v in st_now.items() if v == READY_NOTIFIED} == set(EXPECTED_AT_START)
    agent(engine, clock, st, at(8))  # idempotent: the same tick again sends nothing new
    assert counts(engine)["notifications"] == len(EXPECTED_AT_START)


def test_running_the_release_step_twice_sends_once(env):
    engine, clock, st = env
    clock.dt = at(8, 5)
    first = notify_ready(engine, MockMailProvider(engine, clock), st, clock)
    second = notify_ready(engine, MockMailProvider(engine, clock), st, clock)
    assert sorted(first.sent) == EXPECTED_AT_START and second.sent == []
    assert counts(engine)["emails_to_assignees"] == len(EXPECTED_AT_START)


# --- today's behaviour: after the start, gate off, no start set -----------------------------------------------


@pytest.mark.parametrize("when", [at(8, 30), at(10, 15)])
def test_after_the_start_the_gate_changes_nothing(tmp_path, when):
    out = {}
    for gate in (True, False):
        st = gate_settings(release_gate_cutover_start=gate)
        (tmp_path / str(gate)).mkdir()
        engine, clock = build(tmp_path / str(gate), st)
        agent(engine, clock, st, when)
        out[gate] = (notified(engine), counts(engine), statuses(engine))
        engine.dispose()
    assert out[True] == out[False]


def test_gate_off_restores_the_old_behaviour(tmp_path):
    st = gate_settings(release_gate_cutover_start=False)
    engine, clock = build(tmp_path, st)
    agent(engine, clock, st, at(7))  # an hour before the start: released at once, as before this fix
    assert notified(engine) == EXPECTED_AT_START
    with Session(engine) as s:
        assert release_gates(s, st).not_before is None


def test_no_effective_start_means_no_start_gate(tmp_path):
    st = gate_settings(cutover_start="")
    engine, clock = build(tmp_path, st)
    agent(engine, clock, st, at(7))
    assert notified(engine) == EXPECTED_AT_START  # exactly the gate-off result
    with Session(engine) as s:
        assert release_gates(s, st).not_before is None


# --- the start moves ------------------------------------------------------------------------------------------


def test_start_moved_to_the_future_after_release_keeps_notified_tasks(env):
    engine, clock, st = env
    agent(engine, clock, st, at(8, 30))
    assert notified(engine) == EXPECTED_AT_START
    set_start(engine, clock, st, mode="at", at=at(12).isoformat())
    agent(engine, clock, st, at(8, 40))
    now_status = statuses(engine)
    assert all(now_status[t] == READY_NOTIFIED for t in EXPECTED_AT_START)  # nothing taken back
    with Session(engine) as s:  # their follow-ups still apply (the ladder only needs Ready - Notified)
        facts = followups.load_facts(s, IST, EXPECTED_AT_START, settings=st)
    assert all(followups.ineligible_reason(f) is None for f in facts.values())
    override_status(engine, None, "I01", "Completed", "done", actor="manager", clock=clock, settings=st)
    agent(engine, clock, st, at(8, 45))
    assert "D01" not in notified(engine)  # a NEW release waits for the new start
    agent(engine, clock, st, at(12))
    assert "D01" in notified(engine)


def test_start_moved_earlier_or_into_the_past_releases_on_the_next_loop_once(tmp_path):
    st = gate_settings(cutover_start="2026-12-05 12:00")
    engine, clock = build(tmp_path, st)
    agent(engine, clock, st, at(8))
    assert counts(engine)["notifications"] == 0
    set_start(engine, clock, st, mode="at", at=at(7).isoformat())  # into the past
    agent(engine, clock, st, at(8, 5))
    assert notified(engine) == EXPECTED_AT_START
    agent(engine, clock, st, at(8, 10))
    assert counts(engine)["emails_to_assignees"] == len(EXPECTED_AT_START)  # one email each
    engine.dispose()


def test_simulated_clock_offset_and_now_plus_minutes(tmp_path):
    st = gate_settings(cutover_start="")
    base = FixedClock(at(7))
    engine, _ = build(tmp_path, st, clock=base)
    clock = SimulatedClock(engine, IST, base=base)
    set_start(engine, clock, st, mode="now_plus", minutes=30)  # start = simulated now + 30 min = 07:30
    agent(engine, clock, st)
    assert counts(engine)["notifications"] == 0
    clock.advance(timedelta(minutes=29))
    agent(engine, clock, st)
    assert counts(engine)["notifications"] == 0
    clock.advance(timedelta(minutes=1))  # simulated 07:30: the start is reached by time travel
    agent(engine, clock, st)
    assert notified(engine) == EXPECTED_AT_START
    engine.dispose()


# --- dated tasks ----------------------------------------------------------------------------------------------


def test_a_dated_start_later_than_the_cutover_start_waits_for_its_own_time(env):
    engine, clock, st = env
    agent(engine, clock, st, at(8))
    assert "X01" not in notified(engine)
    with Session(engine) as s:
        waiting = {w.task_id: w for w in evaluate(load_task_views(s, IST, st), at(9), paused=False).waiting}
    assert any("planned start" in r for r in waiting["X01"].reasons)
    assert not any(CUTOVER_START_NOT_REACHED in r for r in waiting["X01"].reasons)
    agent(engine, clock, st, at(10))
    assert "X01" in notified(engine)


# --- what the Dashboard and Readiness page show ---------------------------------------------------------------


def _categories(engine, st, now):
    with Session(engine) as s:
        snap = snapshot(s, make_principal(s, role="Cutover Manager"), now, st)
    return snap.rows


def test_before_the_start_every_held_task_is_waiting_with_the_reason(env):
    engine, clock, st = env
    rows = _categories(engine, st, at(7))
    work = work_rows(rows)
    assert {r.group for r in work} == {Category.WAITING}
    assert all(CUTOVER_START_NOT_REACHED in r.category_note for r in work)
    d01 = next(r for r in work if r.task_id == "D01")
    assert "waiting on I01" in d01.category_note  # combined with the other reasons
    k = kpis(rows)
    with Session(engine) as s:
        total = s.scalar(select(func.count()).select_from(Task).where(Task.removed.is_(False)))
    assert k["total"] == total - 1 == len(work)  # the plan total minus the one Auto summary task
    with Session(engine) as s:  # the Readiness page's evaluate() agrees: nothing ready, all waiting
        res = evaluate(load_task_views(s, IST, st), at(7), paused=False)
    assert res.ready == [] and res.unassigned_ready == [] and len(res.waiting) == len(work)
    assert res.waiting[0].starts_at == at(8)


def test_paused_before_the_start_shows_waiting_not_held(env):
    engine, clock, st = env
    with Session(engine) as s, s.begin():
        set_paused(s, True, actor="manager", reason="test", sim_utc=to_naive_utc(at(7)))
    assert {r.group for r in work_rows(_categories(engine, st, at(7)))} == {Category.WAITING}
    after = {r.task_id: r.group for r in _categories(engine, st, at(8, 30))}
    assert after["I01"] == Category.HELD  # after the start the pause is what holds it, as today


@pytest.mark.parametrize("when", [at(6), at(7, 59), at(8), at(9, 30), at(10)])
def test_categories_and_the_agent_never_disagree(env, when):
    engine, clock, st = env
    with Session(engine) as s:
        views = load_task_views(s, IST, st)
    ready = {t.task_id for t in evaluate(views, when, paused=False).ready}
    shown = {t for t, v in views.items() if not v.auto_summary
             and classify(v, views, when, False).category == Category.READY_NOTIFIED and v.status == NOT_STARTED}
    assert shown == ready


def test_load_task_views_requires_settings():
    import inspect

    from cutover.engine import task_repo

    for fn in (task_repo.load_task_views, task_repo.set_task_status, task_repo.override_status,
               task_repo.load_forecast_inputs):
        p = inspect.signature(fn).parameters["settings"]
        assert p.default is inspect.Parameter.empty, fn.__name__  # no silent gate-off default


def test_the_waiting_definition_mentions_the_cutover_start():
    from cutover.engine.categories import DESCRIPTION

    assert "cutover start has not been reached" in DESCRIPTION[Category.WAITING]
