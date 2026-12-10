"""FR-05 / FR-04 follow-ups end to end: DB + mock mail, time moved explicitly (time travel)."""

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from cutover.adapters.mail_mock import MockMailProvider
from cutover.adapters.plan_excel import ExcelPlanSource
from cutover.agent.main import tick
from cutover.config import Settings
from cutover.db import Event, Followup, Message, Notification, Task, init_db, make_engine, set_paused
from cutover.engine import followups
from cutover.engine.followups import load_facts, next_step, process_followups
from cutover.engine.handlers import process_replies
from cutover.engine.notifier import notify_ready, resend_notification
from cutover.engine.plan_store import run_import
from cutover.engine.status import BLOCKED, COMPLETED, IN_PROGRESS, READY_NOTIFIED
from cutover.engine.task_repo import override_status
from llm_fakes import FakeLLM, result
from plan_helpers import FixedClock, write_plan

IST = ZoneInfo("Asia/Kolkata")
T1, T2, MGR, OUT = "tester1@example.com", "tester2@example.com", "manager@example.com", "outsider@example.com"


def at(h, m=0, day=5):
    return datetime(2026, 12, day, h, m, tzinfo=IST)


def settings(allow=(T1, T2, MGR), **kw) -> Settings:
    kw.setdefault("cutover_manager_email", MGR)
    return Settings(database_url="sqlite://", allowlist_emails=",".join(allow), **kw)


def row(task_id, name, email, backup=None):
    return {"Task ID": task_id, "Task Name": name, "System Details": "S4 PNE", "Cutover Phase": "Tech Cutover",
            "Stream": "Basis", "Primary Email": email, "Backup Email": backup, "Assigned To": "Asha",
            "Start Date": datetime(2026, 12, 5), "Start Time": "08:00", "Duration": "2h", "Status": "Not Started"}


@pytest.fixture
def env(tmp_path):
    path = write_plan(tmp_path / "plan.xlsx", [
        row("A", "Open client", T1, backup=T2),
        row("C", "No backup task", T1),
        row("D", "Outsider backup", T1, backup=OUT),
    ])
    engine = make_engine(f"sqlite:///{tmp_path / 'db.sqlite'}")
    init_db(engine)
    clock = FixedClock(at(8, 30))
    run_import(engine, ExcelPlanSource(path), settings(), clock, actor="test")
    notify_ready(engine, MockMailProvider(engine, clock), settings(), clock)  # all three notified at 08:30
    yield engine, clock, ExcelPlanSource(path)
    engine.dispose()


def run(env, when, s=None, mailer=None):
    engine, clock, _ = env
    clock.dt = when
    return process_followups(engine, mailer or MockMailProvider(engine, clock), s or settings(), clock)


def steps(engine, task_id):
    with Session(engine) as s:
        return [(f.episode, f.step, f.number, f.outcome, f.recipient) for f in s.scalars(
            select(Followup).where(Followup.task_id == task_id).order_by(Followup.id))]


def mails(engine, to, task_id=None):
    with Session(engine) as s:
        q = select(Message).where(Message.direction == "out", Message.to_addr == to).order_by(Message.id)
        return [m for m in s.scalars(q) if task_id is None or m.task_id == task_id]


def status(engine, tid):
    with Session(engine) as s:
        return s.get(Task, tid).status


def reply(env, body, sender=T1, task="A"):
    engine, clock, _ = env
    MockMailProvider(engine, clock).inject_inbound(from_addr=sender, subject=f"Re: [CUT:{task}] x", body=body)


def test_notify_stamps_simulated_time_and_planned_end(env):
    engine, _, _ = env
    with Session(engine) as s:
        a = s.get(Task, "A")
        assert a.ready_notified_sim_utc == datetime(2026, 12, 5, 3, 0)  # 08:30 IST
        assert a.planned_end_utc == datetime(2026, 12, 5, 4, 30)       # 10:00 IST


def test_full_ladder_for_task_with_backup(env):
    engine, _, _ = env
    assert run(env, at(10, 19)).fired == []
    run(env, at(10, 20))
    [r1] = mails(engine, T1, "A")[1:]  # [0] is the ready email
    assert "[CUT:A] Reminder 1: overdue task Open client" in r1.subject and "Reminder 1 of 2" in r1.body
    assert "Overdue by:    20 min" in r1.body
    run(env, at(10, 49))
    assert len(mails(engine, T1, "A")) == 2
    run(env, at(10, 50))
    assert "If it is still open after this reminder" in mails(engine, T1, "A")[-1].body
    run(env, at(11, 20))
    [b] = mails(engine, T2, "A")
    assert "[CUT:A] Backup needed" in b.subject and "after 2 reminder(s)" in b.body
    run(env, at(11, 50))
    esc = [m for m in mails(engine, MGR, "A")]
    assert len(esc) == 1 and "[CUT:" not in esc[0].subject and "ESCALATION - overdue task A" in esc[0].subject
    assert "reminder 1 to tester1@example.com: sent" in esc[0].body and "backup to tester2@example.com: sent" in esc[0].body
    assert "workstream lead: nobody to contact (no Workstream Lead for stream 'Basis'" in esc[0].body
    run(env, at(23))
    assert steps(engine, "A") == [(0, "reminder", 1, "sent", T1), (0, "reminder", 2, "sent", T1),
                                  (0, "backup", 1, "sent", T2), (0, "workstream_lead", 1, "no_contact", None),
                                  (0, "manager", 1, "sent", MGR), (0, "leadership", 1, "no_contact", None)]
    assert status(engine, "A") == READY_NOTIFIED  # follow-ups never change status
    with Session(engine) as s:
        evs = s.scalars(select(Event).where(Event.event_type == "followup_fired", Event.entity_id == "A")).all()
    assert len(evs) == 6 and all(e.actor == "agent" for e in evs)


def test_no_backup_escalates_to_manager_in_same_tick(env):
    engine, _, _ = env
    for t in (at(10, 20), at(10, 50)):
        run(env, t)
    rep = run(env, at(11, 20))
    assert [f for f in rep.fired if f[0] == "C"] == [
        ("C", "backup", 1, "no_backup"), ("C", "workstream_lead", 1, "no_contact"), ("C", "manager", 1, "sent")]
    [esc] = mails(engine, MGR, "C")
    assert "backup: nobody to contact (overdue after reminders: no backup assignee in the plan)" in esc.body


def test_backup_not_allowlisted_escalates_to_manager_in_same_tick(env):
    engine, _, _ = env
    for t in (at(10, 20), at(10, 50), at(11, 20)):
        run(env, t)
    assert steps(engine, "D")[2:] == [(0, "backup", 1, "skipped", OUT), (0, "workstream_lead", 1, "no_contact", None),
                                      (0, "manager", 1, "sent", MGR)]
    with Session(engine) as s:
        n = s.scalars(select(Notification).where(Notification.task_id == "D",
                                                 Notification.kind == "backup_escalation")).one()
    assert n.state == "skipped" and "ALLOWLIST" in n.reason


def test_primary_not_allowlisted_reminder_skipped_but_ladder_continues(env):
    engine, _, _ = env
    s = settings(allow=(T2, MGR))
    run(env, at(10, 20), s)
    assert steps(engine, "A") == [(0, "reminder", 1, "skipped", T1)]
    assert run(env, at(10, 49), s).fired == []
    run(env, at(10, 50), s)
    assert steps(engine, "A")[-1][:4] == (0, "reminder", 2, "skipped")


def test_manager_address_missing_is_recorded(env):
    engine, _, _ = env
    s = settings(cutover_manager_email="")
    for t in (at(10, 20), at(10, 50), at(11, 20), at(11, 50)):
        run(env, t, s)
    assert steps(engine, "A")[-3:] == [(0, "workstream_lead", 1, "no_contact", None),
                                       (0, "manager", 1, "no_contact", None), (0, "leadership", 1, "no_contact", None)]


def test_idempotent_rerun_restart_and_race(env):
    engine, clock, _ = env
    run(env, at(10, 20))
    before = (steps(engine, "A"), len(mails(engine, T1)))
    assert run(env, at(10, 20)).fired == []
    assert run(env, at(10, 20), mailer=MockMailProvider(engine, clock)).fired == []  # "restart"
    assert (steps(engine, "A"), len(mails(engine, T1))) == before

    # race: another process fires reminder 2 between our read and our insert
    clock.dt = at(10, 50)
    with Session(engine) as s:
        stale = load_facts(s, IST, ["A"])["A"]
    step = next_step(stale, at(10, 50), settings())
    run(env, at(10, 50))  # "the other process"
    rep = followups.FollowupReport()
    assert followups._fire(engine, MockMailProvider(engine, clock), settings(), clock, stale, step, rep) is None
    assert [x[2] for x in steps(engine, "A")] == [1, 2] and len(mails(engine, T1, "A")) == 3


def test_pause_holds_everything_then_one_step_on_resume(env):
    engine, _, _ = env
    with Session(engine) as s, s.begin():
        set_paused(s, True, actor="manager", reason="check", sim_utc=datetime(2026, 12, 5))
    rep = run(env, at(12))
    assert rep.paused and steps(engine, "A") == []
    with Session(engine) as s, s.begin():
        set_paused(s, False, actor="manager", reason="go", sim_utc=datetime(2026, 12, 5))
    run(env, at(12))
    assert [x[1:3] for x in steps(engine, "A")] == [("reminder", 1)]
    assert run(env, at(12, 29)).fired == []
    run(env, at(12, 30))
    assert [x[1:3] for x in steps(engine, "A")] == [("reminder", 1), ("reminder", 2)]


def test_done_reply_stops_the_ladder(env):
    engine, clock, plan = env
    run(env, at(10, 20))
    reply(env, "DONE")
    clock.dt = at(10, 30)
    process_replies(engine, MockMailProvider(engine, clock), FakeLLM(result("COMPLETED", 0.97, evidence_quote="DONE")),
                    settings(), clock, plan)
    assert status(engine, "A") == COMPLETED
    run(env, at(10, 50))
    run(env, at(13))
    assert [x[1:3] for x in steps(engine, "A")] == [("reminder", 1)]


def test_blocked_stops_and_progress_resumes_with_reply_delay(env):
    engine, clock, plan = env
    run(env, at(10, 20))
    reply(env, "IF-12 down")
    clock.dt = at(10, 30)
    process_replies(engine, MockMailProvider(engine, clock), FakeLLM(result("BLOCKED", 0.9, evidence_quote="IF-12 down")),
                    settings(), clock, plan)
    assert status(engine, "A") == BLOCKED
    assert all(t != "A" for t, *_ in run(env, at(10, 50)).fired)  # Blocked: no follow-up
    reply(env, "fixed, working on it again")
    clock.dt = at(11)
    process_replies(engine, MockMailProvider(engine, clock),
                    FakeLLM(result("PROGRESS_UPDATE", 0.9, evidence_quote="working on it again")), settings(), clock,
                    plan)
    assert status(engine, "A") == IN_PROGRESS
    run(env, at(11, 29))
    assert [x[1:3] for x in steps(engine, "A")] == [("reminder", 1)]  # delayed by the reply until 11:30
    run(env, at(11, 30))
    assert [x[1:3] for x in steps(engine, "A")] == [("reminder", 1), ("reminder", 2)]  # same episode resumes


def test_override_starts_new_episode_counted_from_override(env):
    engine, clock, plan = env
    for t in (at(10, 20), at(10, 50), at(11, 20), at(11, 50)):
        run(env, t)
    clock.dt = at(12)
    override_status(engine, plan, "A", IN_PROGRESS, "assignee called, still working", actor="manager", clock=clock, settings=settings())
    assert all(t != "A" for t, *_ in run(env, at(12, 19)).fired)  # new episode: grace counts from 12:00
    run(env, at(12, 20))
    assert steps(engine, "A")[-1] == (1, "reminder", 1, "sent", T1)


def test_failed_reminder_can_be_resent(env):
    from test_notifier import FailingProvider

    engine, clock, _ = env
    clock.dt = at(10, 20)
    process_followups(engine, FailingProvider(engine, clock), settings(), clock)
    assert steps(engine, "A")[0][3] == "failed"
    with Session(engine) as s:
        n = s.scalars(select(Notification).where(Notification.task_id == "A", Notification.kind == "reminder")).one()
    resend_notification(engine, MockMailProvider(engine, clock), settings(), clock, n.id, actor="manager",
                        reason="mail server back")
    assert "Reminder 1 of 2" in mails(engine, T1, "A")[-1].body


def test_tick_processes_reply_before_reminder(env):
    engine, clock, plan = env
    reply(env, "DONE")
    clock.dt = at(10, 20)
    tick(engine, clock, settings(), 1, MockMailProvider(engine, clock),
         FakeLLM(result("COMPLETED", 0.97, evidence_quote="DONE")), plan)
    assert status(engine, "A") == COMPLETED and steps(engine, "A") == []
    assert [x[1] for x in steps(engine, "C")] == ["reminder"]  # other overdue tasks still reminded
