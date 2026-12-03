"""FR-11 hierarchical escalation end to end: Assignee -> backup -> Workstream Lead ->
Cutover Manager -> Leadership, driven by time travel, on an UNDATED plan anchored by
CUTOVER_START, with contacts from the People sheet. Mock mail (plus a stubbed real
provider for DRY_RUN and the hourly cap)."""

from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from cutover.adapters.mail_mock import MockMailProvider
from cutover.adapters.plan_excel import ExcelPlanSource
from cutover.config import Settings
from cutover.db import Followup, Message, Notification, init_db, is_paused, make_engine, set_paused
from cutover.engine.followups import process_followups
from cutover.engine.notifier import notify_ready
from cutover.engine.plan_store import run_import
from plan_helpers import FixedClock, write_plan
from test_followup_runner import at
from test_notifier import FakeRealProvider

A1, B1, LEAD, CM2, BOSS1, BOSS2, MGR = (
    "asha@example.com", "ben@example.com", "lead@example.com", "cm2@example.com",
    "boss1@example.com", "boss2@example.com", "manager@example.com")
EVERYONE = (A1, B1, LEAD, CM2, BOSS1, BOSS2, MGR)
PEOPLE = [
    {"email": LEAD, "name": "Lena Lead", "role": "Workstream Lead", "stream": "basis"},
    {"email": CM2, "name": "Carl CM", "role": "cutover manager"},
    {"email": BOSS1, "name": "Bea Boss", "role": "Leadership"},
    {"email": BOSS2, "name": "Bo Boss", "role": "Leadership"},
]


def settings(allow=EVERYONE, **kw) -> Settings:
    kw.setdefault("cutover_manager_email", MGR)
    kw.setdefault("cutover_start", "2026-12-05T08:00")
    return Settings(database_url="sqlite://", allowlist_emails=",".join(allow), **kw)


def row(task_id, stream, preds=None, dur="2h"):
    """No Start/End dates at all: the plan the PoC really has."""
    return {"Task ID": task_id, "Task Name": f"Task {task_id}", "Cutover Phase": "Tech Cutover", "Stream": stream,
            "Primary Email": A1, "Backup Email": B1, "Assigned To": "Asha", "Duration": dur,
            "Predecessors": preds, "Status": "Not Started"}


class RealClock(FixedClock):
    """FixedClock that reports a zero simulated-clock offset (real sends need it)."""

    def offset(self):
        return timedelta(0)


@pytest.fixture
def env(tmp_path):
    path = write_plan(tmp_path / "plan.xlsx", [row("A", "Basis"), row("P", "PMO"), row("Z", "Basis", "A", "1h")],
                      people=PEOPLE)
    engine = make_engine(f"sqlite:///{tmp_path / 'db.sqlite'}")
    init_db(engine)
    clock = RealClock(at(8))
    run_import(engine, ExcelPlanSource(path), settings(), clock, actor="test")
    notify_ready(engine, MockMailProvider(engine, clock), settings(), clock)  # A and P notified at 08:00
    yield engine, clock, tmp_path
    engine.dispose()


def run(env, when, s=None, mailer=None):
    engine, clock, _ = env
    clock.dt = when
    return process_followups(engine, mailer or MockMailProvider(engine, clock), s or settings(), clock)


def steps(engine, task_id):
    with Session(engine) as s:
        return [(f.step, f.outcome, f.recipient) for f in s.scalars(
            select(Followup).where(Followup.task_id == task_id).order_by(Followup.id))]


def mails(engine, to, task_id):
    with Session(engine) as s:
        return list(s.scalars(select(Message).where(Message.direction == "out", Message.to_addr == to,
                                                    Message.task_id == task_id).order_by(Message.id)))


def test_full_hierarchy_one_level_per_interval_on_derived_planned_end(env):
    """A: derived planned end 10:00 (CUTOVER_START 08:00 + 2h). Defaults 20/30/2/30."""
    engine, _, _ = env
    timeline = [(at(10, 20), ("reminder", "sent", A1)), (at(10, 50), ("reminder", "sent", A1)),
                (at(11, 20), ("backup", "sent", B1)), (at(11, 50), ("workstream_lead", "sent", LEAD)),
                (at(12, 20), ("manager", "sent", f"{MGR}, {CM2}")),
                (at(12, 50), ("leadership", "sent", f"{BOSS1}, {BOSS2}"))]
    for when, expected in timeline:
        assert [f for f in run(env, when - timedelta(minutes=1)).fired if f[0] == "A"] == []  # not early
        run(env, when)
        assert steps(engine, "A")[-1] == expected
    assert len(steps(engine, "A")) == 6

    [lead] = mails(engine, LEAD, "A")
    assert lead.subject.endswith("ESCALATION (Workstream Lead) - overdue task A: Task A")
    assert "Hello Lena Lead" in lead.body and "[CUT:" not in lead.subject
    assert "(derived from CUTOVER_START)" in lead.body and "Overdue by:    1 h 50 min" in lead.body
    for boss in (BOSS1, BOSS2):  # one email per leadership person
        [m] = mails(engine, boss, "A")
        assert "LEADERSHIP ESCALATION - overdue task A" in m.subject and "cutover forecast slip" in m.subject
        assert "Critical path:  A -> Z" in m.body and "ON THE CRITICAL PATH" in m.body
        assert "workstream lead to lead@example.com: sent" in m.body
    assert len(mails(engine, MGR, "A")) == len(mails(engine, CM2, "A")) == 1


def test_rerun_and_restart_send_nothing_twice(env):
    engine, clock, tmp_path = env
    for when in (at(10, 20), at(10, 50), at(11, 20), at(11, 50), at(12, 20), at(12, 50)):
        run(env, when)
    with Session(engine) as s:
        before = (s.query(Message).count(), s.query(Notification).count(), s.query(Followup).count())
    assert run(env, at(12, 50)).fired == []
    restarted = make_engine(f"sqlite:///{tmp_path / 'db.sqlite'}")  # "docker compose restart agent"
    try:
        clock.dt = at(23)
        assert process_followups(restarted, MockMailProvider(restarted, clock), settings(), clock).fired == []
    finally:
        restarted.dispose()
    with Session(engine) as s:
        assert (s.query(Message).count(), s.query(Notification).count(), s.query(Followup).count()) == before


def test_stream_without_lead_is_no_contact_and_manager_at_once(env):
    engine, _, _ = env
    for when in (at(10, 20), at(10, 50), at(11, 20)):
        run(env, when)
    rep = run(env, at(11, 50))
    assert [f for f in rep.fired if f[0] == "P"] == [("P", "workstream_lead", 1, "no_contact"),
                                                     ("P", "manager", 1, "sent")]
    with Session(engine) as s:
        f = s.scalars(select(Followup).where(Followup.task_id == "P", Followup.step == "workstream_lead")).one()
    assert "no Workstream Lead for stream 'PMO'" in f.reason
    assert run(env, at(12, 20)).fired == [("A", "manager", 1, "sent"), ("P", "leadership", 1, "sent")]


def test_pause_holds_leadership_until_resumed(env):
    engine, _, _ = env
    for when in (at(10, 20), at(10, 50), at(11, 20), at(11, 50), at(12, 20)):
        run(env, when)
    with Session(engine) as s, s.begin():
        set_paused(s, True, actor="manager", reason="war room", sim_utc=at(12, 30).replace(tzinfo=None))
    assert run(env, at(14)).paused and mails(engine, BOSS1, "A") == []
    with Session(engine) as s, s.begin():
        set_paused(s, False, actor="manager", reason="go", sim_utc=at(14).replace(tzinfo=None))
    run(env, at(14))
    assert len(mails(engine, BOSS1, "A")) == 1


def test_leadership_not_allowlisted_is_skipped_others_still_get_it(env):
    engine, _, _ = env
    s = settings(allow=tuple(e for e in EVERYONE if e != BOSS2))
    for when in (at(10, 20), at(10, 50), at(11, 20), at(11, 50), at(12, 20), at(12, 50)):
        run(env, when, s)
    assert steps(engine, "A")[-1][:2] == ("leadership", "sent")
    assert mails(engine, BOSS2, "A") == [] and len(mails(engine, BOSS1, "A")) == 1
    with Session(engine) as ses:
        n = ses.scalars(select(Notification).where(Notification.recipient == BOSS2)).all()
    assert {x.state for x in n} == {"skipped"}


def test_nobody_reachable_at_leadership_ends_the_ladder(env):
    engine, _, _ = env
    s = settings(allow=tuple(e for e in EVERYONE if e not in (BOSS1, BOSS2)))
    for when in (at(10, 20), at(10, 50), at(11, 20), at(11, 50), at(12, 20), at(12, 50), at(23)):
        run(env, when, s)
    assert steps(engine, "A")[-1] == ("leadership", "skipped", f"{BOSS1}, {BOSS2}")


def test_dry_run_real_provider_records_but_sends_nothing(env):
    engine, _, _ = env
    fake = FakeRealProvider()
    for when in (at(10, 20), at(10, 50), at(11, 20), at(11, 50), at(12, 20), at(12, 50)):
        run(env, when, settings(dry_run=True), mailer=fake)
    assert fake.sent == []
    assert [o for _, o, _ in steps(engine, "A")] == ["dry_run"] * 6


def test_hourly_cap_auto_pauses_the_ladder(env):
    engine, _, _ = env
    fake = FakeRealProvider()
    s = settings(dry_run=False, max_outbound_per_hour=1)
    run(env, at(10, 20), s, mailer=fake)
    assert len(fake.sent) == 1  # reminder for A; P's reminder hits the cap
    with Session(engine) as ses:
        assert is_paused(ses)
    assert run(env, at(23), s, mailer=fake).paused and len(fake.sent) == 1


def test_without_cutover_start_undated_tasks_get_no_followups(env):
    engine, _, _ = env
    assert run(env, at(23), settings(cutover_start="")).fired == []
    assert steps(engine, "A") == []


@pytest.mark.parametrize("kind,to", [("workstream_lead_escalation", LEAD), ("leadership_escalation", BOSS1)])
def test_failed_escalation_above_backup_can_be_resent(env, kind, to):
    """Regression (Phase 7): Resend of the new kinds used the reply-email renderer and failed."""
    from cutover.engine.notifier import resend_notification

    engine, clock, _ = env

    class Down(MockMailProvider):
        def send(self, email):
            raise ConnectionError("SMTP down")

    for when in (at(10, 20), at(10, 50), at(11, 20)):
        run(env, when)
    run(env, at(11, 50), mailer=Down(engine, clock))
    run(env, at(12, 20))
    run(env, at(12, 50), mailer=Down(engine, clock))
    with Session(engine) as s:
        n = s.scalars(select(Notification).where(Notification.kind == kind, Notification.recipient == to,
                                                 Notification.task_id == "A")).one()
    assert n.state == "failed"
    resend_notification(engine, MockMailProvider(engine, clock), settings(), clock, n.id, actor="manager",
                        reason="mail server back")
    [m] = mails(engine, to, "A")
    assert "ESCALATION" in m.subject


def test_hourly_cap_counts_recipients_of_one_step(env):
    """Regression: a step to several people reserved them all before delivering any, so
    the cap only counted already-sent rows and let the whole batch through."""
    engine, _, _ = env
    for when in (at(10, 20), at(10, 50), at(11, 20), at(11, 50)):
        run(env, when)  # mock: no cap
    fake = FakeRealProvider()
    run(env, at(12, 20), settings(dry_run=False, max_outbound_per_hour=1), mailer=fake)
    # manager step has two recipients (MGR, CM2): the 2nd hits the cap and auto-pauses,
    # and the send-time guard then holds back the 1st too: nothing leaves while paused
    assert fake.sent == []
    with Session(engine) as s:
        assert is_paused(s)


def test_simulated_reply_after_escalations_keeps_the_task_tag(env):
    """Regression (found by the Phase 9 end-to-end run): the simulated reply threaded onto the
    last email about the task - the untagged Leadership escalation - so 'DONE' lost its task."""
    from cutover.adapters.mail_mock import simulate_reply

    engine, clock, _ = env
    for when in (at(10, 20), at(10, 50), at(11, 20), at(11, 50), at(12, 20), at(12, 50)):
        run(env, when)
    msg = simulate_reply(engine, clock, "A", A1, "DONE")
    assert msg.task_id == "A" and "[CUT:A]" in msg.subject and "Reminder 2" in msg.subject
