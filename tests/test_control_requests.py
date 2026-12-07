"""Phase 11 request queue: the UI enqueues, the agent executes (first step of the tick),
refusals and failures are recorded, nothing runs twice, and audit events only grow."""

import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from cutover.adapters.mail_mock import MockMailProvider
from cutover.adapters.plan_excel import ExcelPlanSource
from cutover.agent.lease import acquire
from cutover.agent.main import tick
from cutover.config import Settings
from cutover.db import ControlRequest, Event, Notification, init_db, make_engine, set_paused
from cutover.engine import control_requests as cr
from cutover.engine import test_lab
from cutover.engine.plan_store import run_import
from plan_helpers import FixedClock, write_plan

IST = ZoneInfo("Asia/Kolkata")
NOW = datetime(2026, 12, 5, 10, 0, tzinfo=IST)
T1 = "tester1@example.com"


def settings(**kw) -> Settings:
    return Settings(database_url="sqlite://", allowlist_emails=T1, **kw)


@pytest.fixture
def engine(tmp_path):
    eng = make_engine(f"sqlite:///{tmp_path / 'q.db'}")
    init_db(eng)
    yield eng
    eng.dispose()


@pytest.fixture
def clock():
    return FixedClock(NOW)


def _enqueue(engine, clock, kind=cr.RESET_TEST, **kw):
    return cr.enqueue(engine, kind=kind, params=kw.pop("params", {"confirm": "RESET"}), requested_by="ui:Cutover Manager",
                      clock=clock, **kw)


def _row(engine, rid) -> ControlRequest:
    with Session(engine) as s:
        return s.get(ControlRequest, rid)


def _events(engine, event_type=None) -> list[Event]:
    with Session(engine) as s:
        q = select(Event).order_by(Event.id)
        if event_type:
            q = q.where(Event.event_type == event_type)
        return list(s.scalars(q))


class Recorder:
    """A fake handler that records its calls and returns (or raises) what it was given."""

    def __init__(self, result=None, raises=None):
        self.calls: list[int] = []
        self.result, self.raises = result if result is not None else {"ok": 1}, raises

    def __call__(self, engine, settings, clock, req):  # noqa: ANN001
        self.calls.append(req.id)
        if self.raises is not None:
            raise self.raises
        return self.result


# --- enqueue (UI side) ------------------------------------------------------------------------


def test_enqueue_stores_one_pending_row_and_one_event_without_the_upload(engine, clock):
    rid = _enqueue(engine, clock, kind=cr.RELOAD_PLAN, params={"keep_statuses": True},
                   payload=b"PK\x03\x04 secret plan bytes", payload_name="new_plan.xlsx")
    req = _row(engine, rid)
    assert (req.state, req.kind, req.requested_by) == (cr.PENDING, cr.RELOAD_PLAN, "ui:Cutover Manager")
    assert json.loads(req.params_json) == {"keep_statuses": True} and req.payload.startswith(b"PK")
    [ev] = _events(engine)
    assert (ev.event_type, ev.entity_id, ev.actor) == ("control_requested", str(rid), "ui:Cutover Manager")
    assert "secret plan bytes" not in (ev.after_json or "") and json.loads(ev.after_json)["upload"] == "new_plan.xlsx"


@pytest.mark.parametrize("kind, payload, match", [
    ("drop_tables", None, "unknown request kind"),
    (cr.RELOAD_PLAN, b"x" * (cr.MAX_PAYLOAD_BYTES + 1), "upload too large"),
])
def test_enqueue_rejects_bad_requests_and_stores_nothing(engine, clock, kind, payload, match):
    with pytest.raises(ValueError, match=match):
        _enqueue(engine, clock, kind=kind, payload=payload)
    with Session(engine) as s:
        assert s.scalar(select(func.count()).select_from(ControlRequest)) == 0
    assert _events(engine) == []


# --- run_pending (agent side) --------------------------------------------------------------------


def test_requests_run_oldest_first_and_record_the_outcome(engine, clock):
    first, second = _enqueue(engine, clock), _enqueue(engine, clock)
    handler = Recorder(result={"tasks_reset": 65})
    assert cr.run_pending(engine, settings(), clock, {cr.RESET_TEST: handler}) == [first, second]
    assert handler.calls == [first, second]
    req = _row(engine, first)
    assert req.state == cr.DONE and json.loads(req.result_json) == {"tasks_reset": 65}
    assert req.started_real_utc is not None and req.finished_real_utc is not None
    done = _events(engine, "control_request_done")
    assert [e.entity_id for e in done] == [str(first), str(second)]
    assert done[0].actor == "agent (requested by ui:Cutover Manager)"


def test_refusal_failure_and_unknown_kind_are_recorded(engine, clock):
    refused = _enqueue(engine, clock, kind=cr.RESET_TEST)
    failed = _enqueue(engine, clock, kind=cr.RELOAD_PLAN, payload=b"bytes", payload_name="p.xlsx")
    unknown = _enqueue(engine, clock, kind=cr.DELETE_OLD_CYCLES)
    handlers = {cr.RESET_TEST: Recorder(raises=cr.Refused("MAIL_PROVIDER is not mock")),
                cr.RELOAD_PLAN: Recorder(raises=RuntimeError("boom for asha@example.com"))}
    cr.run_pending(engine, settings(), clock, handlers)
    assert (_row(engine, refused).state, json.loads(_row(engine, refused).result_json)) == \
           (cr.REFUSED, {"reason": "MAIL_PROVIDER is not mock"})
    f = _row(engine, failed)
    err = json.loads(f.result_json)["error"]
    assert f.state == cr.FAILED and err.startswith("RuntimeError") and "asha@example.com" not in err  # redacted
    assert f.payload is None  # the upload is not kept once handled
    u = _row(engine, unknown)
    assert u.state == cr.REFUSED and "not available in this agent version" in json.loads(u.result_json)["reason"]
    assert [e.event_type for e in _events(engine)][-3:] == \
           ["control_request_refused", "control_request_failed", "control_request_refused"]


def test_a_request_left_running_is_failed_and_never_rerun(engine, clock):
    rid = _enqueue(engine, clock)
    with Session(engine) as s, s.begin():
        s.get(ControlRequest, rid).state = cr.RUNNING  # the agent died mid-request
    handler = Recorder()
    assert cr.run_pending(engine, settings(), clock, {cr.RESET_TEST: handler}) == []
    assert handler.calls == []
    req = _row(engine, rid)
    assert req.state == cr.FAILED and json.loads(req.result_json) == {"error": cr.INTERRUPTED}


def test_a_handled_request_never_runs_twice(engine, clock):
    rid = _enqueue(engine, clock)
    handler = Recorder()
    cr.run_pending(engine, settings(), clock, {cr.RESET_TEST: handler})
    assert cr.run_pending(engine, settings(), clock, {cr.RESET_TEST: handler}) == []
    assert handler.calls == [rid]


def test_requests_run_while_the_agent_is_paused(engine, clock):
    with Session(engine) as s, s.begin():
        set_paused(s, True, actor="manager", reason="before reset", sim_utc=NOW.replace(tzinfo=None))
    handler = Recorder()
    rid = _enqueue(engine, clock)
    cr.run_pending(engine, settings(), clock, {cr.RESET_TEST: handler})
    assert handler.calls == [rid] and _row(engine, rid).state == cr.DONE


def test_audit_events_only_grow(engine, clock):
    seen = 0
    for handler in (Recorder(), Recorder(raises=cr.Refused("no")), Recorder(raises=ValueError("x"))):
        _enqueue(engine, clock)
        cr.run_pending(engine, settings(), clock, {cr.RESET_TEST: handler})
        ids = [e.id for e in _events(engine)]
        assert len(ids) > seen and ids == sorted(ids)
        seen = len(ids)


def test_request_views_newest_first(engine, clock):
    a, b = _enqueue(engine, clock), _enqueue(engine, clock, kind=cr.RELOAD_PLAN)
    cr.run_pending(engine, settings(), clock, {cr.RESET_TEST: Recorder({"n": 1})})
    views = cr.request_views(engine)
    assert [(v.id, v.state) for v in views] == [(b, cr.REFUSED), (a, cr.DONE)]
    assert views[1].result == {"n": 1}


def test_agent_running_follows_the_lease(engine):
    assert cr.agent_running(engine) is False  # Test lab: "waiting for the agent"
    assert acquire(engine, "agent-1", ttl_seconds=60)
    assert cr.agent_running(engine) is True


# --- the agent tick -------------------------------------------------------------------------------


def test_tick_runs_control_requests_before_anything_is_sent(engine, clock, tmp_path, monkeypatch):
    path = write_plan(tmp_path / "plan.xlsx", [{
        "Task ID": "A", "Task Name": "Open client", "Stream": "Basis", "Primary Email": T1, "Assigned To": "Asha",
        "Start Date": datetime(2026, 12, 5), "Start Time": "08:00", "Duration": "2h", "Status": "Not Started"}])
    run_import(engine, ExcelPlanSource(path), settings(), clock, actor="test")
    seen_notifications: list[int] = []

    def handler(engine_, settings_, clock_, req):  # noqa: ANN001
        with Session(engine_) as s:
            seen_notifications.append(s.scalar(select(func.count()).select_from(Notification)))
        return {}

    monkeypatch.setitem(test_lab.HANDLERS, cr.RESET_TEST, handler)
    rid = _enqueue(engine, clock)
    tick(engine, clock, settings(), 1, mailer=MockMailProvider(engine, clock))
    assert _row(engine, rid).state == cr.DONE
    assert seen_notifications == [0]  # ran before notify_ready ...
    with Session(engine) as s:
        assert s.scalar(select(func.count()).select_from(Notification)) == 1  # ... which then sent in the same tick


def test_all_four_test_lab_actions_are_registered():
    """Unknown kinds are refused (test_refusal_failure_and_unknown_kind_are_recorded); every kind
    the Test lab can enqueue has a handler in the agent."""
    assert set(cr.KINDS) == set(test_lab.HANDLERS)
