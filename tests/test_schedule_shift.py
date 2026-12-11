"""v0.28 production schedule shift - core: delta, preview, THE lock, the request writer, the alarm, the undated plan.

Local plan files only here (the SharePoint write path: tests/test_schedule_shift_write.py)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest
from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from cutover.clock import CLOCK_OFFSET_KEY
from cutover.db import ControlRequest, Event, Task, init_db, make_engine, set_state
from cutover.engine import control_requests as cr
from cutover.engine import schedule_shift as ss
from cutover.engine.access import Principal, Role
from cutover.engine.admin_access import AdminActor, admin_token
from cutover.engine.cm_access import CutoverManagerAccessError, CutoverManagerActor, cm_token
from cutover.engine.cutover_start import SOURCE_LAB, SOURCE_SHIFT, effective_cutover_start, set_cutover_start
from cutover.engine.plan_watch import STATE_KEY as SEEN_KEY
from cutover.engine.plan_watch import check_plan_file
from cutover.engine.plan_writeback import EXTERNAL_KEY
from cutover.engine.task_repo import set_task_status
from cutover.engine.test_lab import HANDLERS
from plan_helpers import FixedClock, write_plan
from test_followup_runner import IST, at, settings as fu_settings
from test_shift_dates import task

CMPW, APW = "cm-pw-28", "admin-pw-28"
CM = CutoverManagerActor(token=cm_token(CMPW))
FUTURE = (datetime.now() + timedelta(days=3650)).timestamp()  # "the file is stable" for the plan watcher


def dated_rows():
    return [
        task("A", **{"Start Date": datetime(2026, 12, 5), "Start Time": "08:00",
                     "End Date": datetime(2026, 12, 5), "End Time": "10:00"}),
        task("B", Predecessors="A", **{"Start Date": datetime(2026, 12, 5, 10, 0),
                                       "End Date": datetime(2026, 12, 5, 12, 0)}),
        task("D"),  # no dates
        {"Task Name": "SECTION 2", "Start Date": datetime(2026, 12, 1), "Start Time": "07:00"},
    ]


def make_env(tmp_path, rows=None, *, start="2026-12-05T08:00", now=None, **kw):  # noqa: ANN001, ANN201
    plan = write_plan(tmp_path / "plan.xlsx", dated_rows() if rows is None else rows)
    settings = fu_settings(cutover_start=start, **kw).model_copy(update={
        "database_url": f"sqlite:///{tmp_path / 'db.sqlite'}", "plan_path": str(plan),
        "ui_admin_password": SecretStr(CMPW), "admin_password": SecretStr(APW)})
    engine = make_engine(settings.database_url)
    init_db(engine)
    clock = FixedClock(now or at(6, day=4))  # a day before the start
    assert check_plan_file(engine, settings, clock, plan, now_real=FUTURE) == "imported"
    return engine, settings, clock, plan


@pytest.fixture
def env(tmp_path):
    e = make_env(tmp_path)
    yield e
    e[0].dispose()


def preview(env, **kw):  # noqa: ANN001, ANN201
    engine, settings, clock, _ = env
    with Session(engine) as s:
        return ss.preview_schedule_shift(s, CM, settings, clock, **kw)


def counts(engine) -> dict:  # noqa: ANN001
    with Session(engine) as s:
        return {"events": s.scalar(select(func.count()).select_from(Event)),
                "requests": s.scalar(select(func.count()).select_from(ControlRequest))}


# --- delta -----------------------------------------------------------------------------------------------


def test_resolve_delta_both_inputs_give_one_whole_minute_delta():
    ref = at(8)
    assert ss.resolve_delta(ref, new_start=at(10, 30) + timedelta(seconds=20)) == timedelta(hours=2, minutes=30)
    assert ss.resolve_delta(ref, shift_minutes=-90) == timedelta(minutes=-90)
    for kw, match in (({}, "either"), ({"new_start": at(9), "shift_minutes": 5}, "either"),
                      ({"shift_minutes": 0}, "zero"), ({"shift_minutes": 10**7}, "one year"),
                      ({"shift_minutes": 1.5}, "whole number"), ({"shift_minutes": True}, "whole number"),
                      ({"new_start": datetime(2026, 12, 5, 9)}, "timezone")):
        with pytest.raises(ss.ShiftRefused, match=match):
            ss.resolve_delta(ref, **kw)
    with pytest.raises(ss.ShiftRefused, match="no cutover start"):
        ss.resolve_delta(None, new_start=at(9))


# --- preview ---------------------------------------------------------------------------------------------


def test_preview_reports_the_plan_and_writes_nothing(env):
    engine, _, _, plan = env
    before, raw = counts(engine), plan.read_bytes()
    pv = preview(env, shift_minutes=24 * 60)
    assert pv.possible, pv.reasons
    assert (pv.tasks_shifted, pv.date_cells, pv.undated, pv.unreadable) == (2, 4, ("D",), ())
    assert pv.first_start == (at(8), at(8, day=6)) and pv.last_end == (at(12), at(12, day=6))
    assert pv.ref_start == at(8) and pv.new_start == at(8, day=6) and pv.delta_minutes == 1440
    assert pv.sha256 and pv.source_type == "local" and not pv.dst_tasks
    assert preview(env, new_start=at(8, day=6)).delta_minutes == 1440  # the other input, the same delta
    assert counts(engine) == before and plan.read_bytes() == raw


def test_preview_without_any_start_uses_the_plans_first_start(tmp_path):
    engine, settings, clock, _ = make_env(tmp_path, start=None)
    with Session(engine) as s:
        pv = ss.preview_schedule_shift(s, CM, settings, clock, shift_minutes=60)
    assert pv.possible and pv.ref_start == at(8) and pv.ref_source == "the plan's first start"


def test_undated_plan_without_a_start_is_refused(tmp_path):
    engine, settings, clock, _ = make_env(tmp_path, [task("A"), task("B")], start=None)
    with Session(engine) as s:
        pv = ss.preview_schedule_shift(s, CM, settings, clock, shift_minutes=60)
    assert not pv.possible and any("no cutover start" in r for r in pv.reasons)


# --- THE lock ----------------------------------------------------------------------------------------------


def lock(env, **kw):  # noqa: ANN001, ANN201
    engine, settings, clock, _ = env
    with Session(engine) as s:
        return ss.schedule_lock(s, settings, clock, **kw)


def test_open_before_the_start(env):
    assert lock(env, new_start=at(8, day=6)) == ss.ScheduleLock(False, ())


def test_locked_once_the_start_is_reached(env):
    env[2].dt = at(8)
    assert "the cutover start has been reached" in lock(env).reasons


def test_locked_when_a_task_is_no_longer_not_started(env):
    engine, settings, clock, _ = env
    with Session(engine) as s, s.begin():
        set_task_status(s, "A", "In Progress", "started", actor="test", clock=clock, settings=settings)
    assert "1 task(s) are no longer Not Started" in lock(env).reasons


def test_locked_when_the_new_start_is_past_or_too_close(env):
    now = env[2].now()
    assert any("15 minutes ahead" in r for r in lock(env, new_start=now - timedelta(hours=1)).reasons)
    assert any("15 minutes ahead" in r for r in lock(env, new_start=now + timedelta(minutes=14)).reasons)
    assert not lock(env, new_start=now + timedelta(minutes=15)).locked
    assert ss.MIN_LEAD_MINUTES == 15


def test_locked_by_clock_offset_source_import_external_change_alarm_queue_and_the_b2_hook(env, monkeypatch):
    engine, settings, clock, _ = env
    cases = [
        (lambda s: set_state(s, CLOCK_OFFSET_KEY, "3600"), "simulated clock is offset"),
        (lambda s: set_state(s, "plan_source_last_read", json.dumps({"ok": False, "error": "x", "at": "2026-12-04"})),
         "last read is not ok"),
        (lambda s: set_state(s, SEEN_KEY, json.dumps({"result": "failed"})), "last plan import failed"),
        (lambda s: set_state(s, EXTERNAL_KEY, json.dumps({"label": "p", "acknowledged": False})), "not acknowledged"),
        (lambda s: set_state(s, ss.ALARM_KEY, json.dumps({"why": "x"})), "alarm"),
        (lambda s: s.add(ControlRequest(kind=cr.SHIFT_SCHEDULE, params_json="{}", requested_by="ui:Cutover Manager",
                                        requested_real_utc=datetime(2026, 12, 4), state=cr.PENDING)), "already queued"),
    ]
    for apply, words in cases:
        with Session(engine) as s, s.begin():
            apply(s)
        reasons = lock(env).reasons
        assert any(words in r for r in reasons), (words, reasons)
    assert len(lock(env).reasons) == len(cases)  # every reason is listed, not only the first
    monkeypatch.setattr(ss, "production_cutover_started", lambda s, st: True)
    assert "the production cutover has started" in lock(env).reasons


def test_locked_when_the_source_was_never_read(tmp_path):
    plan = write_plan(tmp_path / "plan.xlsx", dated_rows())
    settings = fu_settings(cutover_start="2026-12-05T08:00").model_copy(update={
        "database_url": f"sqlite:///{tmp_path / 'db.sqlite'}", "plan_path": str(plan)})
    engine = make_engine(settings.database_url)
    init_db(engine)
    with Session(engine) as s:
        assert "the agent has not read the plan source yet" in ss.schedule_lock(s, settings, FixedClock(at(6))).reasons


# --- the request writer --------------------------------------------------------------------------------------


def request(env, pv=None, **kw):  # noqa: ANN001, ANN201
    engine, settings, clock, _ = env
    kw.setdefault("reason", "Go-live moved by the steering committee")
    kw.setdefault("confirm", ss.SHIFT_CONFIRM)
    return ss.request_schedule_shift(engine, CM, settings, clock, preview=pv or preview(env, shift_minutes=60), **kw)


@pytest.mark.parametrize("kw, match", [
    ({"confirm": "shift schedule"}, "SHIFT SCHEDULE"), ({"confirm": ""}, "SHIFT SCHEDULE"),
    ({"reason": ""}, "reason is required"), ({"reason": "   "}, "reason is required"),
    ({"reason": "x" * 501}, "longer than 500"), ({"reason": "ok\x07"}, "control characters"),
])
def test_request_needs_the_word_and_a_clean_reason(env, kw, match):
    before = counts(env[0])
    with pytest.raises(ss.ShiftRefused, match=match):
        request(env, **kw)
    assert counts(env[0]) == before


def test_request_refuses_a_locked_or_impossible_preview(env):
    engine, settings, clock, _ = env
    pv = preview(env, shift_minutes=60)
    clock.dt = at(9)  # the start passed after the preview
    with pytest.raises(ss.ShiftRefused, match="locked"):
        request(env, pv)
    with pytest.raises(ss.ShiftRefused, match="not possible"):
        request(env, preview(env, shift_minutes=60))
    assert counts(engine)["requests"] == 0


def test_request_is_queued_with_the_preview_and_audited_as_the_cutover_manager(env):
    engine = env[0]
    rid = request(env)
    with Session(engine) as s:
        req = s.get(ControlRequest, rid)
        ev = s.scalars(select(Event).where(Event.event_type == "control_requested")).one()
    params = json.loads(req.params_json)
    assert req.kind == cr.SHIFT_SCHEDULE and req.requested_by == "ui:Cutover Manager" and req.state == cr.PENDING
    assert params["delta_minutes"] == 60 and params["date_cells"] == 4 and params["sha256"]
    assert ev.actor == "ui:Cutover Manager"


def test_a_second_request_is_refused_while_one_is_queued(env):
    pv = preview(env, shift_minutes=60)
    request(env, pv)
    with pytest.raises(ss.ShiftRefused, match="already queued"):
        request(env, pv)  # the same (stale) preview: the writer checks the lock again


# --- daylight saving ---------------------------------------------------------------------------------------


def test_a_shift_across_daylight_saving_is_shown_and_must_be_acknowledged(tmp_path):
    from zoneinfo import ZoneInfo

    ny = ZoneInfo("America/New_York")
    rows = [task("A", **{"Start Date": datetime(2026, 3, 7), "Start Time": "08:00"}),
            task("B", **{"Start Date": datetime(2026, 3, 1), "Start Time": "08:00"})]
    engine, settings, clock, _ = make_env(tmp_path, rows, start="2026-03-01T08:00", timezone="America/New_York",
                                          now=datetime(2026, 2, 20, 8, tzinfo=ny))
    with Session(engine) as s:
        pv = ss.preview_schedule_shift(s, CM, settings, clock, shift_minutes=24 * 60)
    assert pv.possible and pv.dst_tasks == ("A",)  # 7 -> 8 March crosses the change; 1 -> 2 March does not
    env = (engine, settings, clock, None)
    with pytest.raises(ss.ShiftRefused, match="daylight-saving"):
        request(env, pv)
    with pytest.raises(ss.ShiftRefused, match="daylight-saving"):
        request(env, pv, dst_acknowledged="yes")
    rid = request(env, pv, dst_acknowledged=True)
    with Session(engine) as s:
        assert json.loads(s.get(ControlRequest, rid).params_json)["dst_acknowledged"] is True


# --- the agent handler: an undated plan (only the start moves) ------------------------------------------------


def run_agent(env):  # noqa: ANN001, ANN201
    engine, settings, clock, _ = env
    cr.run_pending(engine, settings, clock, HANDLERS)
    return cr.request_views(engine)[0]


def test_undated_plan_moves_only_the_start_and_records_zero_cells(tmp_path):
    env = make_env(tmp_path, [task("A"), task("B", Predecessors="A")])
    engine, settings, clock, plan = env
    raw = plan.read_bytes()
    request(env, preview(env, shift_minutes=120))
    view = run_agent(env)
    assert view.state == "done", view.result
    assert plan.read_bytes() == raw
    with Session(engine) as s:
        assert effective_cutover_start(s, settings) == (at(10), SOURCE_SHIFT)
        ev = s.scalars(select(Event).where(Event.event_type == ss.EVENT_SHIFTED)).one()
    after = json.loads(ev.after_json)
    assert ev.actor == "ui:Cutover Manager" and ev.reason == "Go-live moved by the steering committee"
    assert after["date_cells"] == 0 and after["tasks_shifted"] == 0 and after["delta_minutes"] == 120
    assert after["write_mode"] == "none (no date cells)" and after["sha256_before"] == after["sha256_after"]
    with Session(engine) as s, s.begin():  # the Test lab sets the start again: its own label comes back
        set_cutover_start(s, settings, at(11), actor="t", sim_utc=datetime(2026, 12, 4), reason="t")
    with Session(engine) as s:
        assert effective_cutover_start(s, settings)[1] == SOURCE_LAB


def test_the_agent_re_checks_the_preview_and_the_lock(env):
    engine, settings, clock, plan = env
    request(env)
    write_plan(plan, dated_rows() + [task("Z")])  # the plan changed after the preview
    assert "changed since the preview" in run_agent(env).result["reason"]
    env2 = (engine, settings, clock, plan)
    assert check_plan_file(engine, settings, clock, plan, now_real=FUTURE) == "imported"
    request(env2)
    clock.dt = at(9)  # the cutover started while the request waited
    view = run_agent(env2)
    assert view.state == "refused" and "start has been reached" in view.result["reason"]
    with Session(engine) as s:
        assert effective_cutover_start(s, settings)[0] == at(8)
        assert s.scalars(select(Event).where(Event.event_type == ss.EVENT_SHIFTED)).all() == []


@pytest.mark.parametrize("params, match", [
    ({}, "SHIFT SCHEDULE"),
    ({"confirm": "SHIFT SCHEDULE"}, "reason"),
    ({"confirm": "SHIFT SCHEDULE", "reason": "r"}, "out of range"),
    ({"confirm": "SHIFT SCHEDULE", "reason": "r", "delta_minutes": True}, "out of range"),
    ({"confirm": "SHIFT SCHEDULE", "reason": "r", "delta_minutes": 60}, "preview is missing"),
])
def test_a_forged_request_row_is_refused(env, params, match):
    engine, _, clock, _ = env
    cr.enqueue(engine, kind=cr.SHIFT_SCHEDULE, params=params, requested_by="ui:Cutover Manager", clock=clock)
    view = run_agent(env)
    assert view.state == "refused" and match in view.result["reason"]


def test_dst_acknowledgement_is_re_checked_by_the_agent(tmp_path):
    from zoneinfo import ZoneInfo

    ny = ZoneInfo("America/New_York")
    engine, settings, clock, plan = make_env(
        tmp_path, [task("A", **{"Start Date": datetime(2026, 3, 7), "Start Time": "08:00"})],
        start="2026-03-07T08:00", timezone="America/New_York", now=datetime(2026, 2, 20, 8, tzinfo=ny))
    with Session(engine) as s:
        pv = ss.preview_schedule_shift(s, CM, settings, clock, shift_minutes=24 * 60)
    params = {"confirm": ss.SHIFT_CONFIRM, "reason": "r", "delta_minutes": 1440, "sha256": pv.sha256,
              "date_cells": 1, "dst_acknowledged": False}
    cr.enqueue(engine, kind=cr.SHIFT_SCHEDULE, params=params, requested_by="ui:Cutover Manager", clock=clock)
    view = run_agent((engine, settings, clock, plan))
    assert view.state == "refused" and "daylight-saving" in view.result["reason"]


# --- the alarm -------------------------------------------------------------------------------------------------


def test_the_alarm_is_cleared_only_with_the_word_and_a_reason(env):
    engine, settings, clock, _ = env
    assert ss.resolve_alarm(engine, CM, settings, clock, confirm=ss.ALARM_CONFIRM, reason="r") is False
    with Session(engine) as s, s.begin():
        ss.raise_alarm(s, clock, why="read-back mismatch", details={"label": "plan.xlsx"}, actor="agent")
    for kw, match in (({"confirm": "clear", "reason": "checked"}, "CLEAR ALARM"),
                      ({"confirm": ss.ALARM_CONFIRM, "reason": ""}, "reason is required")):
        with pytest.raises(ss.ShiftRefused, match=match):
            ss.resolve_alarm(engine, CM, settings, clock, **kw)
    assert lock(env).locked
    assert ss.resolve_alarm(engine, CM, settings, clock, confirm=ss.ALARM_CONFIRM, reason="file checked by hand")
    with Session(engine) as s:
        ev = s.scalars(select(Event).where(Event.event_type == "schedule_shift_alarm_resolved")).one()
        assert ss.alarm(s) is None
    assert ev.actor == "ui:Cutover Manager" and ev.reason == "file checked by hand" and not lock(env).locked


# --- only the Cutover Manager ------------------------------------------------------------------------------


BAD = (None, "Cutover Manager", Principal(Role.CUTOVER_MANAGER), AdminActor(token=admin_token(APW)),
       CutoverManagerActor(token="forged"), CutoverManagerActor(token=cm_token("old")))


def test_every_writer_refuses_admin_forged_none_and_an_empty_password(env):
    engine, settings, clock, _ = env
    pv = preview(env, shift_minutes=60)
    empty = settings.model_copy(update={"ui_admin_password": SecretStr("")})
    calls = [
        lambda who, st: ss.preview_schedule_shift(Session(engine), who, st, clock, shift_minutes=60),
        lambda who, st: ss.request_schedule_shift(engine, who, st, clock, preview=pv, reason="r",
                                                  confirm=ss.SHIFT_CONFIRM),
        lambda who, st: ss.resolve_alarm(engine, who, st, clock, confirm=ss.ALARM_CONFIRM, reason="r"),
    ]
    for call in calls:
        for bad in BAD:
            with pytest.raises(CutoverManagerAccessError):
                call(bad, settings)
        with pytest.raises(CutoverManagerAccessError):
            call(CM, empty)
    assert counts(engine)["requests"] == 0


def test_tasks_are_unchanged_by_a_preview(env):
    engine = env[0]
    with Session(engine) as s:
        before = {t.task_id: (t.planned_start_utc, t.planned_end_utc) for t in s.scalars(select(Task))}
    preview(env, shift_minutes=-60)
    with Session(engine) as s:
        assert before == {t.task_id: (t.planned_start_utc, t.planned_end_utc) for t in s.scalars(select(Task))}
    assert IST  # the plan's TIMEZONE in these tests
