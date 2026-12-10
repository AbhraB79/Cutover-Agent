"""FR-14 overdue group chat: the pure rule (who, when) and the end-to-end flow with the
mock ChatProvider, driven by time travel on an undated plan anchored by CUTOVER_START."""

import json
from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from cutover.adapters.chat_base import ChatProvider
from cutover.adapters.chat_mock import MockChatProvider
from cutover.adapters.mail_mock import MockMailProvider
from cutover.adapters.plan_excel import ExcelPlanSource
from cutover.agent.main import tick
from cutover.config import Settings
from cutover.db import ChatPost, Event, MockChat, MockChatMessage, init_db, is_paused, make_engine, set_paused
from cutover.engine.notifier import notify_ready
from cutover.engine.overdue_chat import ChatFacts, ineligible_reason, is_due, members, process_overdue_chats
from cutover.engine.plan_store import run_import
from cutover.engine.task_repo import override_status
from plan_helpers import FixedClock, write_plan
from test_followup_runner import IST, at

A1, B1, MA, MB, CM2, MGR, OUT = ("asha@example.com", "ben@example.com", "mgr.asha@example.com",
                                 "mgr.ben@example.com", "cm2@example.com", "manager@example.com",
                                 "outsider@example.com")
EVERYONE = (A1, B1, MA, MB, CM2, MGR)


def settings(allow=EVERYONE, **kw) -> Settings:
    kw.setdefault("cutover_manager_email", MGR)
    kw.setdefault("cutover_start", "2026-12-05T08:00")
    return Settings(database_url="sqlite://", allowlist_emails=",".join(allow), **kw)


# --- pure rule ------------------------------------------------------------------------------


def facts(**kw) -> ChatFacts:
    base = dict(task_id="A", status="Ready - Notified", planned_end=at(10), primary_email=A1, backup_email=B1,
                primary_manager=MA, backup_manager=MB, manager_emails=(CM2,))
    base.update(kw)
    return ChatFacts(**base)


def test_due_only_when_more_than_threshold_overdue():
    s = settings()
    assert not is_due(facts(), at(10, 30), s)  # exactly 30 min: not "more than"
    assert is_due(facts(), at(10, 30) + timedelta(seconds=1), s)
    assert not is_due(facts(), at(10, 44), settings(teams_chat_overdue_min=45))


@pytest.mark.parametrize("status,ok", [("Ready - Notified", True), ("In Progress", True), ("blocked", True),
                                       ("On Hold - Manager", False), ("Not Started", False), ("Completed", False)])
def test_status_rule(status, ok):
    assert (ineligible_reason(facts(status=status)) is None) is ok


def test_no_planned_end_removed_quarantined_never_due():
    for kw in ({"planned_end": None}, {"removed": True}, {"quarantined": True}):
        assert not is_due(facts(**kw), at(23), settings())
    assert "CUTOVER_START" in ineligible_reason(facts(planned_end=None))


def test_members_fr14_order_and_dedup():
    s = settings()
    assert members(facts(), s) == (A1, B1, MGR, CM2, MA, MB)
    f = facts(backup_email=A1.upper(), backup_manager=MA, manager_emails=(MGR,), primary_manager=None)
    assert members(f, s) == (A1, MGR, MA)


# --- end to end --------------------------------------------------------------------------------


PEOPLE = [{"email": A1, "name": "Asha", "manager_email": MA}, {"email": B1, "name": "Ben", "manager_email": MB},
          {"email": CM2, "name": "Carl", "role": "Cutover Manager"}]


def row(task_id, stream="Basis", dur="2h", primary=A1, backup=B1):
    return {"Task ID": task_id, "Task Name": f"Task {task_id}", "Stream": stream, "Primary Email": primary,
            "Backup Email": backup, "Assigned To": "Asha", "Duration": dur, "Status": "Not Started"}


class RealClock(FixedClock):
    def offset(self):
        return timedelta(0)


class FakeRealChat(ChatProvider):
    name, is_real = "fakechat", True

    def __init__(self):
        self.chats, self.posts = [], []

    def create_chat(self, chat):
        self.chats.append(chat)
        return f"c{len(self.chats)}"

    def post_message(self, chat_id, body):
        self.posts.append((chat_id, body))
        return f"m{len(self.posts)}"

    def fetch_replies(self):  # Teams replies: the inbound side is not exercised by these outbound tests
        return []


class CrashingChat(MockChatProvider):
    def create_chat(self, chat):
        raise SystemExit("container killed")


@pytest.fixture
def env(tmp_path):
    path = write_plan(tmp_path / "plan.xlsx", [row("A"), row("C", primary=A1, backup=OUT)], people=PEOPLE)
    engine = make_engine(f"sqlite:///{tmp_path / 'db.sqlite'}")
    init_db(engine)
    clock = RealClock(at(8))
    run_import(engine, ExcelPlanSource(path), settings(), clock, actor="test")
    notify_ready(engine, MockMailProvider(engine, clock), settings(), clock)  # both notified at 08:00
    yield engine, clock, ExcelPlanSource(path), tmp_path
    engine.dispose()


def run(env, when, s=None, provider=None):
    engine, clock, _, _ = env
    clock.dt = when
    return process_overdue_chats(engine, provider or MockChatProvider(engine, clock), s or settings(), clock)


def posts(engine, task_id=None):
    with Session(engine) as s:
        q = select(ChatPost).order_by(ChatPost.id)
        return [(p.task_id, p.episode, p.state) for p in s.scalars(q) if task_id in (None, p.task_id)]


def chats(engine):
    with Session(engine) as s:
        return [(c.task_id, json.loads(c.members_json), c.topic,
                 [m.body for m in s.scalars(select(MockChatMessage).where(MockChatMessage.chat_id == c.chat_id))])
                for c in s.scalars(select(MockChat).order_by(MockChat.sim_utc, MockChat.chat_id))]


def test_time_travel_one_chat_per_task_with_fr14_members(env):
    engine, _, _, _ = env
    assert run(env, at(10, 30)).posted == []  # derived planned end 10:00 + 30 min: not yet
    rep = run(env, at(10, 31))
    assert sorted(rep.posted) == ["A", "C"]
    by_task = {c[0]: c for c in chats(engine)}
    _, mem, topic, [body] = by_task["A"]
    assert mem == [A1, B1, MGR, CM2, MA, MB]
    assert topic == "[CUT:A] Overdue: Task A"
    assert "Overdue by:    31 min" in body and "(derived from CUTOVER_START)" in body
    assert "Cutover end:" in body and "[CUT:A]" in body
    assert by_task["C"][1] == [A1, MGR, CM2, MA]  # outsider backup left out (not allow-listed)
    with Session(engine) as s:
        c = s.scalars(select(ChatPost).where(ChatPost.task_id == "C")).one()
        ev = s.scalars(select(Event).where(Event.event_type == "chat_posted", Event.entity_id == "A")).one()
    assert json.loads(c.excluded_json) == {OUT: "not in ALLOWLIST_EMAILS"}
    assert ev.actor == "agent" and "FR-14" in ev.reason
    for when in (at(11), at(23)):  # later ticks: nothing new
        assert run(env, when).posted == []
    assert len(chats(engine)) == 2


def test_restart_does_not_create_a_second_chat(env):
    engine, clock, _, tmp_path = env
    run(env, at(10, 31))
    restarted = make_engine(f"sqlite:///{tmp_path / 'db.sqlite'}")
    try:
        clock.dt = at(12)
        assert process_overdue_chats(restarted, MockChatProvider(restarted, clock), settings(), clock).posted == []
    finally:
        restarted.dispose()
    assert len(chats(engine)) == 2


def test_override_starts_new_episode_with_one_new_chat(env):
    engine, clock, plan, _ = env
    run(env, at(10, 31))
    clock.dt = at(11)
    override_status(engine, plan, "A", "Blocked", "waiting for Basis", actor="manager", clock=clock, settings=settings())
    rep = run(env, at(11, 5))
    assert rep.posted == ["A"]  # Blocked and still overdue: new episode, new chat
    assert posts(engine, "A") == [("A", 0, "sent"), ("A", 1, "sent")]
    assert run(env, at(12)).posted == []
    override_status(engine, plan, "A", "On Hold - Manager", "manager takes it", actor="manager", clock=clock, settings=settings())
    assert run(env, at(13)).posted == []  # On Hold: no chat


def test_pause_holds_then_resume_posts_once(env):
    engine, _, _, _ = env
    with Session(engine) as s, s.begin():
        set_paused(s, True, actor="manager", reason="war room", sim_utc=at(10).replace(tzinfo=None))
    assert run(env, at(11)).paused and chats(engine) == []
    with Session(engine) as s, s.begin():
        set_paused(s, False, actor="manager", reason="go", sim_utc=at(11).replace(tzinfo=None))
    assert sorted(run(env, at(11)).posted) == ["A", "C"]
    assert run(env, at(11)).posted == []


def test_nobody_allowlisted_is_skipped_once_and_upgrades_later(env):
    engine, _, _, _ = env
    s = settings(allow=("nobody@example.com",))
    rep = run(env, at(10, 31), s)
    assert {t for t, _ in rep.skipped} == {"A", "C"} and chats(engine) == []
    assert run(env, at(11), s).skipped == []  # recorded once, no new events every loop
    assert sorted(run(env, at(11, 30)).posted) == ["A", "C"]  # allow-list fixed: skipped upgrades


def test_crash_mid_send_leaves_reserved_and_never_reposts(env):
    engine, clock, _, _ = env
    with pytest.raises(SystemExit):
        run(env, at(10, 31), provider=CrashingChat(engine, clock))
    assert posts(engine)[0][2] == "reserved"
    run(env, at(11))
    assert ("A", 0, "reserved") in posts(engine) and [c[0] for c in chats(engine)].count("A") == 0


def test_failed_provider_records_failed(env):
    engine, clock, _, _ = env

    class Down(MockChatProvider):
        def post_message(self, chat_id, body):
            raise ConnectionError("Teams down")

    rep = run(env, at(10, 31), provider=Down(engine, clock))
    assert sorted(rep.failed) == ["A", "C"] and {p[2] for p in posts(engine)} == {"failed"}
    assert run(env, at(11)).posted == []  # never retried automatically


def test_dry_run_real_provider_records_and_sends_nothing(env):
    engine, _, _, _ = env
    fake = FakeRealChat()
    rep = run(env, at(10, 31), settings(dry_run=True), provider=fake)
    assert sorted(rep.dry_run) == ["A", "C"] and fake.chats == []
    with Session(engine) as s:
        assert all(p.body and "OVERDUE TASK" in p.body for p in s.scalars(select(ChatPost)))
    assert run(env, at(11), settings(dry_run=True), provider=fake).dry_run == []  # once per key


def test_real_provider_needs_zero_clock_offset(env):
    engine, clock, _, _ = env

    class Offset(RealClock):
        def offset(self):
            return timedelta(hours=1)

    fake = FakeRealChat()
    c = Offset(at(10, 31))
    rep = process_overdue_chats(engine, fake, settings(dry_run=False), c)
    assert fake.chats == [] and {t for t, _ in rep.skipped} == {"A", "C"}
    with Session(engine) as s:
        assert "offset" in s.scalars(select(ChatPost)).first().reason


def test_hourly_cap_shared_with_email_auto_pauses(env):
    engine, _, _, _ = env
    fake = FakeRealChat()
    rep = run(env, at(10, 31), settings(dry_run=False, max_outbound_per_hour=1), provider=fake)
    assert len(fake.chats) == 1 and rep.auto_paused
    with Session(engine) as s:
        assert is_paused(s)


def test_tick_runs_overdue_chats(env):
    engine, clock, plan, _ = env
    clock.dt = at(10, 31)
    tick(engine, clock, settings(), 1, mailer=MockMailProvider(engine, clock), chat=MockChatProvider(engine, clock))
    assert len(chats(engine)) == 2
