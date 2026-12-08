"""FR-13 scheduled dashboard email: clock-aligned slots, time travel, idempotency,
recipients, safety rules, content and Resend."""

import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from cutover.adapters.mail_mock import MockMailProvider
from cutover.adapters.plan_excel import ExcelPlanSource
from cutover.agent.main import tick
from cutover.config import Settings
from cutover.db import DashboardDigest, Event, Message, Notification, init_db, is_paused, make_engine, set_paused
from cutover.engine.dashboard_email import send_digest, slot_key, slot_start
from cutover.engine.notifier import notify_ready, resend_notification
from cutover.engine.plan_store import run_import
from plan_helpers import FixedClock, write_plan
from test_followup_runner import IST, at
from test_notifier import FakeRealProvider

A1, MGR, CM2, BOSS, OUT = ("asha@example.com", "manager@example.com", "cm2@example.com", "boss@example.com",
                           "outsider@example.com")
PEOPLE = [{"email": CM2, "name": "Carl", "role": "Cutover Manager"},
          {"email": BOSS, "name": "Bea", "role": "Leadership"}]


def settings(allow=(A1, MGR, CM2, BOSS), **kw) -> Settings:
    kw.setdefault("cutover_manager_email", MGR)
    kw.setdefault("cutover_start", "2026-12-05T08:00")
    return Settings(database_url="sqlite://", allowlist_emails=",".join(allow), **kw)


class RealClock(FixedClock):
    def offset(self):
        return timedelta(0)


def row(task_id, preds=None, dur="2h"):
    return {"Task ID": task_id, "Task Name": f"Task {task_id}", "Stream": "Basis", "Primary Email": A1,
            "Assigned To": "Asha", "Duration": dur, "Predecessors": preds, "Status": "Not Started"}


@pytest.fixture
def env(tmp_path):
    path = write_plan(tmp_path / "plan.xlsx", [row("A"), row("B", "A")], people=PEOPLE)
    engine = make_engine(f"sqlite:///{tmp_path / 'db.sqlite'}")
    init_db(engine)
    clock = RealClock(at(8))
    run_import(engine, ExcelPlanSource(path), settings(), clock, actor="test")
    notify_ready(engine, MockMailProvider(engine, clock), settings(), clock)
    yield engine, clock, tmp_path
    engine.dispose()


def run(env, when, s=None, mailer=None, **kw):
    engine, clock, _ = env
    clock.dt = when
    return send_digest(engine, mailer or MockMailProvider(engine, clock), s or settings(), clock, **kw)


def digests(engine, to=BOSS):
    with Session(engine) as s:
        return list(s.scalars(select(Message).where(Message.direction == "out", Message.to_addr == to,
                                                    Message.task_id.is_(None)).order_by(Message.id)))


# --- pure ---------------------------------------------------------------------------------


def test_slots_are_clock_aligned():
    assert slot_start(at(10, 59), 60) == datetime(2026, 12, 5, 5, 0, tzinfo=UTC)  # 10:59 IST = 05:29 UTC
    assert slot_start(at(10, 30), 60) == slot_start(at(10, 59), 60)  # IST is UTC+5:30: one slot
    assert slot_key(at(10, 29), 60) != slot_key(at(10, 30), 60)
    assert slot_key(at(10, 14), 15) == "slot:2026-12-05T04:30Z"


# --- end to end ---------------------------------------------------------------------------


def test_one_digest_per_slot_to_manager_and_leadership(env):
    engine, _, _ = env
    rep = run(env, at(10, 30))
    assert rep.created == "slot:2026-12-05T05:00Z" and sorted(rep.notify.sent) == ["(no task)"] * 3
    for to in (MGR, CM2, BOSS):
        assert len(digests(engine, to)) == 1
    assert digests(engine, A1) == []  # assignees never get it
    for when in (at(10, 45), at(11, 29)):  # same slot: nothing more
        assert run(env, when).created is None and len(digests(engine)) == 1
    run(env, at(11, 30))
    assert len(digests(engine)) == 2


def test_time_travel_jump_sends_one_not_a_burst(env):
    engine, _, _ = env
    run(env, at(10, 30))
    run(env, at(10, 30, day=6))  # +1 day: 24 slots skipped, one digest for the current slot
    assert len(digests(engine)) == 2
    with Session(engine) as s:
        assert s.query(DashboardDigest).count() == 2


def test_restart_and_rerun_send_nothing_twice(env):
    engine, clock, tmp_path = env
    run(env, at(10, 30))
    restarted = make_engine(f"sqlite:///{tmp_path / 'db.sqlite'}")
    try:
        clock.dt = at(10, 40)
        rep = send_digest(restarted, MockMailProvider(restarted, clock), settings(), clock)
        assert rep.created is None and rep.notify.sent == []
    finally:
        restarted.dispose()
    assert len(digests(engine)) == 1


def test_content_counts_forecast_overdue_and_at_risk(env):
    engine, _, _ = env
    run(env, at(10, 30))  # A (2h from 08:00) not done: overdue 30 min, B waits
    [m] = digests(engine)
    assert "Cutover status 2026-12-05 10:30: Progress 0%, 1 overdue, forecast slip +2 h 30 min" in m.subject
    assert m.subject.startswith("[PoC]")
    b = m.body
    assert "Tasks:            2   (Progress 0%)" in b and "Overdue:          1" in b
    assert "Planned end:     2026-12-05 12:00" in b and "Forecast end:    2026-12-05 14:30" in b
    assert "OVER the threshold of 30 min" in b and "Critical path:   A -> B" in b
    assert "- A  Task A  30 min late, Ready - Notified, CRITICAL" in b
    assert "- B  Task B  slip +2 h 30 min, on the critical path" in b
    assert "No Workstream Lead in People for stream(s): Basis" in b


def test_without_anchor_says_cannot_forecast(env):
    engine, _, _ = env
    run(env, at(10, 30), settings(cutover_start=""))
    assert "cannot be forecast (2 task(s)" in digests(engine)[0].body


def test_pause_blocks_and_resume_sends_current_slot(env):
    engine, _, _ = env
    with Session(engine) as s, s.begin():
        set_paused(s, True, actor="manager", reason="hold", sim_utc=at(10).replace(tzinfo=None))
    assert run(env, at(10, 30)).paused and digests(engine) == []
    with Session(engine) as s, s.begin():
        set_paused(s, False, actor="manager", reason="go", sim_utc=at(10).replace(tzinfo=None))
    run(env, at(10, 45))
    assert len(digests(engine)) == 1


def test_not_allowlisted_recipient_skipped_others_sent(env):
    engine, _, _ = env
    run(env, at(10, 30), settings(allow=(A1, MGR, CM2)))
    assert digests(engine, BOSS) == [] and len(digests(engine, MGR)) == 1
    with Session(engine) as s:
        n = s.scalars(select(Notification).where(Notification.recipient == BOSS)).one()
    assert n.state == "skipped" and n.kind == "dashboard_digest" and n.task_id is None


def test_dry_run_real_provider_stores_copy_sends_nothing(env):
    engine, _, _ = env
    fake = FakeRealProvider()
    rep = run(env, at(10, 30), settings(dry_run=True), mailer=fake)
    assert fake.sent == [] and len(rep.notify.dry_run) == 3
    with Session(engine) as s:
        assert all(m.dry_run for m in s.scalars(select(Message).where(Message.task_id.is_(None))))


def test_hourly_cap_auto_pauses(env):
    engine, _, _ = env
    fake = FakeRealProvider()
    rep = run(env, at(10, 30), settings(dry_run=False, max_outbound_per_hour=1), mailer=fake)
    # the 2nd reservation hits the cap and auto-pauses; the OutboundGuard then holds back the
    # 1st as well (nothing leaves while paused). It stays 'skipped' and goes out after resume.
    assert fake.sent == [] and rep.notify.auto_paused
    with Session(engine) as s:
        assert is_paused(s)
        first = s.scalars(select(Notification).where(Notification.recipient == MGR)).one()
    assert first.state == "skipped" and "global pause" in first.reason


def test_manual_send_is_audited_and_separate_from_schedule(env):
    engine, _, _ = env
    run(env, at(10, 30))
    rep = run(env, at(10, 40), manual=True, actor="ui")
    assert rep.created.startswith("manual:") and len(digests(engine)) == 2
    with Session(engine) as s:
        ev = s.scalars(select(Event).where(Event.event_type == "dashboard_digest_created")
                       .order_by(Event.id.desc())).first()
    assert ev.actor == "ui" and ev.reason == "manual send"
    assert run(env, at(10, 50)).created is None  # the scheduled slot was already sent


def test_failed_digest_can_be_resent_with_the_same_text(env):
    engine, clock, _ = env

    class Down(MockMailProvider):
        def send(self, email):
            raise ConnectionError("SMTP down")

    run(env, at(10, 30), mailer=Down(engine, clock))
    with Session(engine) as s:
        n = s.scalars(select(Notification).where(Notification.recipient == BOSS)).one()
        stored = s.get(DashboardDigest, n.sequence).body
    assert n.state == "failed"
    clock.dt = at(13)  # later: the task data changed, the report must not
    resend_notification(engine, MockMailProvider(engine, clock), settings(), clock, n.id, actor="manager",
                        reason="mail back")
    assert digests(engine)[0].body == stored


def test_no_recipients_records_digest_and_sends_nothing(env, tmp_path):
    engine, _, _ = env
    with Session(engine) as s, s.begin():
        from cutover.db import Person
        s.query(Person).delete()
    rep = run(env, at(10, 30), settings(cutover_manager_email=""))
    assert rep.created and rep.notify.sent == []
    with Session(engine) as s:
        assert json.loads(s.scalars(select(DashboardDigest)).one().recipients_json) == []


def test_tick_sends_the_digest(env):
    engine, clock, _ = env
    clock.dt = at(10, 30)
    tick(engine, clock, settings(), 1, mailer=MockMailProvider(engine, clock))
    tick(engine, clock, settings(), 2, mailer=MockMailProvider(engine, clock))
    assert len(digests(engine)) == 1
