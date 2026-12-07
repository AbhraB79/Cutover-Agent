"""Phase 11 Test lab - Delete old tests: permanently removes the simulated data of OLD cycles
(mock providers only), never audit events, never the test in progress, never records of real sends."""

import json

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from cutover.db import (
    CYCLE_CURRENT,
    CYCLE_DELETED,
    CYCLE_MODELS,
    CYCLE_OLD,
    Event,
    Message,
    Notification,
    TestCycle,
)
from cutover.engine import control_requests as cr
from cutover.engine.test_lab import HANDLERS
from test_followup_runner import T1, at, settings as fu_settings
from test_test_cycles import T, _notify, _one_of_each, _out, _reset, engine, mail_env  # noqa: F401 - fixtures

TABLES = {m.__tablename__ for m in CYCLE_MODELS}


@pytest.fixture
def three(engine):  # noqa: F811 - the imported fixture
    """Cycles 1 and 2 old, 3 current; one row of every simulated table in each."""
    with Session(engine) as s, s.begin():
        s.get(TestCycle, 1).state = CYCLE_OLD
        s.add_all([TestCycle(id=2, state=CYCLE_OLD, started_real_utc=T, started_by="test"),
                   TestCycle(id=3, state=CYCLE_CURRENT, started_real_utc=T, started_by="test")])
    for c in (1, 2, 3):
        with Session(engine) as s, s.begin():
            s.add_all(_one_of_each(c, cycle_id=c))
    return engine


def counts(engine, cycle) -> dict[str, int]:
    with Session(engine) as s:
        return {m.__tablename__: s.scalar(select(func.count()).select_from(m).where(m.cycle_id == cycle))
                for m in CYCLE_MODELS}


def event_ids(engine) -> list[int]:
    with Session(engine) as s:
        return list(s.scalars(select(Event.id).order_by(Event.id)))


def request(engine, settings=None, **params):
    params.setdefault("confirm", "DELETE")
    from plan_helpers import FixedClock

    clock = FixedClock(at(9))
    cr.enqueue(engine, kind=cr.DELETE_OLD_CYCLES, params=params, requested_by="ui:Cutover Manager", clock=clock)
    cr.run_pending(engine, settings or fu_settings(), clock, HANDLERS)
    return cr.request_views(engine)[0]


def test_delete_one_old_cycle_and_nothing_else(three):
    before_events = event_ids(three)
    view = request(three, cycles=[1])
    assert view.state == "done", view.result
    assert view.result["deleted"] == {t: 1 for t in TABLES}
    assert counts(three, 1) == {t: 0 for t in TABLES}
    assert counts(three, 2) == {t: 1 for t in TABLES} and counts(three, 3) == {t: 1 for t in TABLES}
    with Session(three) as s:
        c1 = s.get(TestCycle, 1)
        assert c1.state == CYCLE_DELETED and c1.deleted_real_utc is not None
        assert json.loads(c1.deleted_counts_json) == {t: 1 for t in TABLES}
        ev = s.scalars(select(Event).where(Event.event_type == "test_cycles_deleted")).one()
        assert json.loads(ev.after_json)["cycles"] == [1] and ev.actor == "agent (requested by ui:Cutover Manager)"
    after = event_ids(three)
    assert after[:len(before_events)] == before_events  # no audit event deleted ...
    assert len(after) == len(before_events) + 3  # ... requested, test_cycles_deleted, request done


def test_delete_all_old_cycles_keeps_the_current_one(three):
    view = request(three, cycles="all")
    assert view.state == "done" and view.result["cycles"] == [1, 2]
    assert view.result["deleted"] == {t: 2 for t in TABLES}
    assert counts(three, 3) == {t: 1 for t in TABLES}
    with Session(three) as s:
        assert [c.state for c in s.scalars(select(TestCycle).order_by(TestCycle.id))] == \
               [CYCLE_DELETED, CYCLE_DELETED, CYCLE_CURRENT]


def _nothing_deleted(engine):
    for c in (1, 2, 3):
        assert counts(engine, c) == {t: 1 for t in TABLES}, c


@pytest.mark.parametrize("cycles, match", [
    ([3], "test in progress"),
    ([1, 3], "test in progress"),
    ([9], "does not exist"),
    ([], "must be a list"),
    ("some", "must be a list"),
    ([True], "must be a list"),
    (None, "must be a list"),
])
def test_bad_targets_are_refused_and_nothing_is_deleted(three, cycles, match):
    view = request(three, cycles=cycles)
    assert view.state == "refused" and match in view.result["reason"]
    _nothing_deleted(three)


def test_already_deleted_and_nothing_old_are_refused(three):
    assert request(three, cycles="all").state == "done"
    again = request(three, cycles=[1])
    assert again.state == "refused" and "already deleted" in again.result["reason"]
    none_left = request(three, cycles="all")
    assert none_left.state == "refused" and "no old tests" in none_left.result["reason"]


@pytest.mark.parametrize("model, field", [(Message, "provider"), (Notification, "provider")])
def test_a_cycle_with_records_of_real_sends_is_kept(three, model, field):
    with Session(three) as s, s.begin():
        row = s.scalars(select(model).where(model.cycle_id == 2)).first()
        setattr(row, field, "imap_smtp")
    view = request(three, cycles="all")
    assert view.state == "refused" and "real sends" in view.result["reason"] and "imap_smtp" in view.result["reason"]
    _nothing_deleted(three)  # all or nothing: cycle 1 was not deleted either


@pytest.mark.parametrize("update", [{"mail_provider": "imap_smtp"}, {"chat_provider": "teams"}])
def test_only_with_mock_providers(three, update):
    view = request(three, fu_settings().model_copy(update=update), cycles="all")
    assert view.state == "refused" and "only with mock providers" in view.result["reason"]
    _nothing_deleted(three)


def test_the_typed_confirmation_is_checked_by_the_agent(three):
    view = request(three, confirm="delete", cycles="all")
    assert view.state == "refused" and "confirmation" in view.result["reason"]
    _nothing_deleted(three)


def test_after_deleting_an_old_cycle_the_current_one_still_sends_once(mail_env):  # noqa: F811
    engine, clock, _ = mail_env
    _notify(engine, clock, at(8, 30))  # cycle 1
    _reset(engine, clock)
    _notify(engine, clock, at(8, 30))  # cycle 2
    assert _out(engine, T1) == [1, 2]
    assert request(engine, cycles=[1]).state == "done"
    _notify(engine, clock, at(8, 31))
    assert _out(engine, T1) == [2]  # cycle 1's email is gone; cycle 2 was not sent again
