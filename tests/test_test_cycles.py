"""Phase 11 test cycles: the before_flush hook in db.py puts every new row of a cycle-scoped
table into the current cycle, and never overwrites a cycle_id that was set explicitly.

The engine cycle-scoping tests (idempotency across cycles) are added to this file next."""

from datetime import datetime

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DatabaseError
from sqlalchemy.orm import Session

from cutover.db import (
    CYCLE_CURRENT,
    CYCLE_MODELS,
    CYCLE_OLD,
    AppState,
    Base,
    ChatPost,
    ChatReply,
    DashboardDigest,
    Event,
    Followup,
    Interpretation,
    Message,
    MockChat,
    MockChatMessage,
    Notification,
    Task,
    TestCycle,
    current_cycle_id,
    get_state,
    init_db,
    make_engine,
    set_state,
    to_naive_utc,
)
from cutover.adapters.chat_mock import MockChatProvider
from cutover.adapters.mail_mock import MockMailProvider
from cutover.adapters.plan_excel import ExcelPlanSource
from cutover.engine.dashboard_email import send_digest
from cutover.engine.followups import load_facts, process_followups
from cutover.engine.forecast_alert import STATE_KEY as FORECAST_ALERT_KEY
from cutover.engine.handlers import process_replies
from cutover.engine.notifier import notify_ready, resend_notification
from cutover.engine.overdue_chat import process_overdue_chats
from cutover.engine.plan_store import run_import
from cutover.engine.status import IN_PROGRESS, NOT_STARTED
from cutover.engine.task_repo import override_status
from plan_helpers import FixedClock, write_plan
from test_dashboard_email import PEOPLE as DG_PEOPLE, row as dg_row, settings as dg_settings
from test_followup_runner import IST, T1, T2, at, row as fu_row, settings as fu_settings
from llm_fakes import FakeLLM
from test_overdue_chat import PEOPLE as CHAT_PEOPLE, RealClock, row as chat_row, settings as chat_settings

T = datetime(2026, 12, 1, 9, 0)
# The 8 tables migration 0008 gave a cycle_id (kept literal on purpose: a new table must be added
# to the migration, CYCLE_MODELS and this list together).
CYCLE_TABLES = {"messages", "notifications", "interpretations", "followups", "chat_posts", "mock_chats",
                "mock_chat_messages", "dashboard_digests", "chat_replies"}


@pytest.fixture
def engine(tmp_path):
    eng = make_engine(f"sqlite:///{tmp_path / 'cycles.db'}")
    init_db(eng)
    with Session(eng) as s, s.begin():
        s.add(Task(task_id="A", name="Open client", created_utc=T, updated_utc=T))
    yield eng
    eng.dispose()


def _start_cycle(engine, cycle_id: int) -> None:
    """Make cycle_id the current cycle (what the reset does; tested on its own later)."""
    with Session(engine) as s, s.begin():
        for c in s.scalars(select(TestCycle).where(TestCycle.state == CYCLE_CURRENT)):
            c.state = CYCLE_OLD
        s.add(TestCycle(id=cycle_id, state=CYCLE_CURRENT, started_real_utc=T, started_by="test"))


def _one_of_each(n: int, **cycle) -> list[Base]:
    """One minimal valid row of every cycle-scoped model; n keeps unique keys apart."""
    return [
        Message(direction="in", provider="mock", message_id=f"<m{n}@mock>", from_addr="a@x.com", subject="s",
                body="b", real_utc=T, sim_utc=T, **cycle),
        Notification(task_id="A", kind="ready", recipient=f"a{n}@x.com", sequence=1, state="sent",
                     created_utc=T, updated_utc=T, **cycle),
        Interpretation(message_id=f"<m{n}@mock>", sender="a@x.com", decision="completed", real_utc=T, sim_utc=T,
                       **cycle),
        Followup(task_id="A", episode=0, step="reminder", number=n, due_sim_utc=T, fired_sim_utc=T,
                 outcome="sent", real_utc=T, **cycle),
        ChatPost(task_id="A", episode=n, kind="overdue_chat", members_json="[]", state="sent", sim_utc=T,
                 created_utc=T, updated_utc=T, **cycle),
        MockChat(chat_id=f"c{n}", topic="t", members_json="[]", external_key=f"overdue_chat:A:{n}", real_utc=T,
                 sim_utc=T, **cycle),
        MockChatMessage(message_id=f"cm{n}", chat_id=f"c{n}", body="b", real_utc=T, sim_utc=T, **cycle),
        DashboardDigest(slot_key=f"slot:{n}", trigger="scheduled", subject="s", body="b", recipients_json="[]",
                        sim_utc=T, real_utc=T, **cycle),
        ChatReply(provider="mock", message_id=f"cr{n}", chat_id=f"c{n}", task_id="A", sender="a@x.com", body="b",
                  sender_verified=True, real_utc=T, sim_utc=T, **cycle),
    ]


def _cycles(engine) -> dict[str, list[int]]:
    with Session(engine) as s:
        return {m.__tablename__: sorted(s.scalars(select(m.cycle_id))) for m in CYCLE_MODELS}


def test_cycle_models_are_exactly_the_tables_with_a_cycle_id():
    with_column = {t.name for t in Base.metadata.sorted_tables if "cycle_id" in t.c}
    assert with_column == CYCLE_TABLES
    assert {m.__tablename__ for m in CYCLE_MODELS} == CYCLE_TABLES
    assert len(CYCLE_MODELS) == 9  # Phase 13c: + chat_replies


def test_new_rows_of_all_cycle_models_join_the_current_cycle(engine):
    with Session(engine) as s, s.begin():
        assert current_cycle_id(s) == 1  # migration 0008
        s.add_all(_one_of_each(1))
    _start_cycle(engine, 2)
    with Session(engine) as s, s.begin():
        assert current_cycle_id(s) == 2
        s.add_all(_one_of_each(2))
    assert _cycles(engine) == {t: [1, 2] for t in CYCLE_TABLES}


def test_an_explicit_cycle_id_is_never_overwritten(engine):
    _start_cycle(engine, 2)
    with Session(engine) as s, s.begin():
        s.add_all(_one_of_each(1, cycle_id=1))  # cycle 2 is current, cycle 1 asked for explicitly
    assert _cycles(engine) == {t: [1] for t in CYCLE_TABLES}


def test_the_hook_also_fills_rows_added_by_a_later_flush_in_the_same_session(engine):
    """An autoflush mid-transaction is a flush too: rows added after it still get a cycle."""
    with Session(engine) as s, s.begin():
        s.add(Message(direction="in", provider="mock", message_id="<x@mock>", from_addr="a@x.com", subject="s",
                      body="b", real_utc=T, sim_utc=T))
        s.flush()
        s.add(Notification(task_id="A", kind="ready", recipient="a@x.com", sequence=1, state="sent",
                           created_utc=T, updated_utc=T))
    assert _cycles(engine)["messages"] == [1] and _cycles(engine)["notifications"] == [1]


def test_no_current_cycle_fails_loudly(engine):
    with Session(engine) as s, s.begin():
        for c in s.scalars(select(TestCycle)):
            c.state = CYCLE_OLD
    with pytest.raises(RuntimeError, match="no current test cycle"), Session(engine) as s, s.begin():
        s.add(Notification(task_id="A", kind="ready", recipient="a@x.com", sequence=1, state="sent",
                           created_utc=T, updated_utc=T))


# --- engine: idempotency holds PER CYCLE (red until the engine is cycle-aware) -----------------


def _reset(engine, clock) -> None:
    """The database part of 'Reset test' (engine.test_lab.start_new_cycle)."""
    from cutover.engine.test_lab import start_new_cycle

    with Session(engine) as s, s.begin():
        start_new_cycle(s, actor="test", sim_utc=to_naive_utc(clock.now()))


def _out(engine, to, task_id="A") -> list[int]:
    """Cycle of every email sent to `to` about task_id, oldest first."""
    with Session(engine) as s:
        return list(s.scalars(select(Message.cycle_id).where(
            Message.direction == "out", Message.to_addr == to, Message.task_id == task_id).order_by(Message.id)))


@pytest.fixture
def mail_env(tmp_path):
    path = write_plan(tmp_path / "plan.xlsx", [fu_row("A", "Open client", T1, backup=T2)])
    eng = make_engine(f"sqlite:///{tmp_path / 'db.sqlite'}")
    init_db(eng)
    clock = FixedClock(at(8, 30))
    run_import(eng, ExcelPlanSource(path), fu_settings(), clock, actor="test")
    yield eng, clock, ExcelPlanSource(path)
    eng.dispose()


def _notify(engine, clock, when):
    clock.dt = when
    return notify_ready(engine, MockMailProvider(engine, clock), fu_settings(), clock)


def _followups(engine, clock, when):
    clock.dt = when
    return process_followups(engine, MockMailProvider(engine, clock), fu_settings(), clock)


def test_ready_email_is_sent_once_per_cycle(mail_env):
    engine, clock, _ = mail_env
    _notify(engine, clock, at(8, 30))
    _notify(engine, clock, at(8, 31))
    assert _out(engine, T1) == [1]
    _reset(engine, clock)
    with Session(engine) as s:
        assert s.get(Task, "A").status == NOT_STARTED
    _notify(engine, clock, at(8, 30))
    _notify(engine, clock, at(8, 31))  # rerun in the same cycle: nothing more
    assert _out(engine, T1) == [1, 2]
    with Session(engine) as s:
        assert sorted((n.cycle_id, n.kind, n.state) for n in s.scalars(select(Notification))) == \
               [(1, "ready", "sent"), (2, "ready", "sent")]


def test_followup_ladder_restarts_in_a_new_cycle(mail_env):
    engine, clock, _ = mail_env
    _notify(engine, clock, at(8, 30))
    _followups(engine, clock, at(10, 20))  # reminder 1, cycle 1
    _reset(engine, clock)
    _notify(engine, clock, at(8, 30))
    assert _followups(engine, clock, at(10, 19)).fired == []
    _followups(engine, clock, at(10, 20))
    _followups(engine, clock, at(10, 20))  # rerun: nothing more
    with Session(engine) as s:
        rows = [(f.cycle_id, f.episode, f.step, f.number) for f in s.scalars(select(Followup).order_by(Followup.id))]
    assert rows == [(1, 0, "reminder", 1), (2, 0, "reminder", 1)]
    assert _out(engine, T1) == [1, 1, 2, 2]  # ready + reminder 1, once per cycle


def test_a_reply_from_an_old_cycle_does_not_count_in_the_new_one(mail_env):
    engine, clock, _ = mail_env
    _notify(engine, clock, at(8, 30))
    with Session(engine) as s, s.begin():
        s.add(Interpretation(message_id="<old@mock>", task_id="A", sender=T1, decision="progress",
                             real_utc=T, sim_utc=to_naive_utc(at(10, 10))))
    _reset(engine, clock)
    _notify(engine, clock, at(8, 30))
    with Session(engine) as s:
        assert load_facts(s, IST, ["A"], settings=fu_settings())["A"].last_reply_at is None


def test_an_override_from_an_old_cycle_does_not_start_the_new_episode(mail_env):
    engine, clock, plan = mail_env
    _notify(engine, clock, at(8, 30))
    clock.dt = at(20)  # cycle 1 travelled far ahead
    override_status(engine, plan, "A", IN_PROGRESS, "old cycle", actor="manager", clock=clock, settings=fu_settings())
    _reset(engine, clock)
    _notify(engine, clock, at(8, 30))
    clock.dt = at(9)
    override_status(engine, plan, "A", IN_PROGRESS, "new cycle", actor="manager", clock=clock, settings=fu_settings())
    with Session(engine) as s:
        facts = load_facts(s, IST, ["A"], settings=fu_settings())["A"]
    assert facts.episode == 1 and facts.episode_started_at == at(9)


def test_unfetched_mail_from_an_old_cycle_is_never_processed(mail_env):
    engine, clock, _ = mail_env
    mock = MockMailProvider(engine, clock)
    old = mock.inject_inbound(from_addr=T1, subject="Re: [CUT:A] x", body="DONE")
    _reset(engine, clock)
    new = mock.inject_inbound(from_addr=T1, subject="Re: [CUT:A] y", body="DONE")
    assert [e.message_id for e in mock.fetch_new()] == [new.message_id]
    with Session(engine) as s:
        assert s.scalars(select(Message.fetched).where(Message.message_id == old.message_id)).one() is False


@pytest.fixture
def chat_env(tmp_path):
    path = write_plan(tmp_path / "plan.xlsx", [chat_row("A")], people=CHAT_PEOPLE)
    eng = make_engine(f"sqlite:///{tmp_path / 'db.sqlite'}")
    init_db(eng)
    clock = RealClock(at(8))
    run_import(eng, ExcelPlanSource(path), chat_settings(), clock, actor="test")
    yield eng, clock
    eng.dispose()


def test_overdue_chat_opens_once_per_cycle(chat_env):
    engine, clock = chat_env

    def chats_at(when):
        clock.dt = when
        return process_overdue_chats(engine, MockChatProvider(engine, clock), chat_settings(), clock).posted

    for _ in range(2):  # cycle 1, then cycle 2
        clock.dt = at(8)
        notify_ready(engine, MockMailProvider(engine, clock), chat_settings(), clock)
        assert chats_at(at(10, 31)) == ["A"]
        assert chats_at(at(11)) == []  # rerun in the same cycle: nothing more
        if _ == 0:
            _reset(engine, clock)
    with Session(engine) as s:
        assert [(c.cycle_id, c.external_key) for c in s.scalars(select(MockChat).order_by(MockChat.real_utc))] == \
               [(1, "overdue_chat:c1:A:0"), (2, "overdue_chat:c2:A:0")]
        assert sorted(s.scalars(select(MockChatMessage.cycle_id))) == [1, 2]
        assert sorted(s.scalars(select(ChatPost.cycle_id))) == [1, 2]


@pytest.fixture
def digest_env(tmp_path):
    path = write_plan(tmp_path / "plan.xlsx", [dg_row("A")], people=DG_PEOPLE)
    eng = make_engine(f"sqlite:///{tmp_path / 'db.sqlite'}")
    init_db(eng)
    clock = RealClock(at(8))
    run_import(eng, ExcelPlanSource(path), dg_settings(), clock, actor="test")
    yield eng, clock
    eng.dispose()


def test_dashboard_digest_slot_is_sent_once_per_cycle(digest_env):
    engine, clock = digest_env

    def digest_at(when):
        clock.dt = when
        return send_digest(engine, MockMailProvider(engine, clock), dg_settings(), clock).created

    assert digest_at(at(10, 30)) == "slot:2026-12-05T05:00Z"
    _reset(engine, clock)
    assert digest_at(at(10, 30)) == "slot:2026-12-05T05:00Z"  # same slot again: the new cycle's own
    assert digest_at(at(10, 45)) is None
    with Session(engine) as s:
        assert [(d.cycle_id, d.slot_key) for d in s.scalars(select(DashboardDigest).order_by(DashboardDigest.id))] \
               == [(1, "slot:2026-12-05T05:00Z"), (2, "slot:2026-12-05T05:00Z")]


# --- engine.test_lab.start_new_cycle: the database core of "Reset test" ------------------------


def test_start_new_cycle_archives_the_old_one_and_resets_runtime_state(engine):
    from cutover.engine.test_lab import start_new_cycle

    with Session(engine) as s, s.begin():
        a = s.get(Task, "A")
        a.status, a.percent_complete, a.followup_episode = "Completed", 100.0, 2
        a.actual_start_utc = a.actual_end_utc = a.ready_notified_sim_utc = T
        a.planned_start_utc = T
        a.comments = "Plan note\n[2026-12-05 10:00 agent] completed by reply"
        set_state(s, "clock_offset_seconds", "3600")
        set_state(s, FORECAST_ALERT_KEY, "{}")
        s.add(Event(real_utc=T, sim_utc=T, actor="agent", event_type="x"))
    with Session(engine) as s, s.begin():
        new = start_new_cycle(s, actor="test", sim_utc=T)
        new_id, first = new.id, new.first_event_id
    with Session(engine) as s:
        c1, c2 = s.get(TestCycle, 1), s.get(TestCycle, new_id)
        assert (c1.state, c2.state, new_id) == (CYCLE_OLD, CYCLE_CURRENT, 2) and c1.ended_real_utc is not None
        a = s.get(Task, "A")
        assert (a.status, a.percent_complete, a.followup_episode, a.comments) == ("Not Started", 0.0, 0, "Plan note")
        assert a.actual_start_utc is a.actual_end_utc is a.ready_notified_sim_utc is None
        assert a.planned_start_utc == T  # plan dates kept
        assert get_state(s, "clock_offset_seconds") == "0" and s.get(AppState, FORECAST_ALERT_KEY) is None
        events = list(s.scalars(select(Event).order_by(Event.id)))
        assert [e.event_type for e in events] == ["x", "test_cycle_started"]  # nothing deleted, one added
        assert first == events[-1].id


def test_events_stay_append_only_across_a_reset(engine):
    from cutover.engine.test_lab import start_new_cycle

    with Session(engine) as s, s.begin():
        start_new_cycle(s, actor="test", sim_utc=T)
    with pytest.raises(DatabaseError, match="append-only"), engine.begin() as c:
        c.execute(text("DELETE FROM events"))


def test_old_cycle_notifications_are_neither_flagged_nor_resendable(mail_env):
    engine, clock, _ = mail_env
    with Session(engine) as s, s.begin():
        s.add_all([Notification(task_id="A", kind="ready", recipient=T1, sequence=1, state="failed",
                                reason="smtp down", created_utc=T, updated_utc=T),
                   Notification(task_id="A", kind="ready", recipient=T2, sequence=1, state="reserved",
                                created_utc=T, updated_utc=T)])
    _reset(engine, clock)
    with Session(engine) as s:
        failed_id = s.scalars(select(Notification.id).where(Notification.state == "failed")).one()
    assert _notify(engine, clock, at(8, 30)).flagged_reserved == []
    with pytest.raises(ValueError, match="old test cycle"):
        resend_notification(engine, MockMailProvider(engine, clock), fu_settings(), clock, failed_id,
                            actor="manager", reason="retry")


def test_escalation_lists_only_this_cycles_steps(mail_env):
    engine, clock, _ = mail_env
    _notify(engine, clock, at(8, 30))
    for t in (at(10, 20), at(10, 50), at(11, 20), at(11, 50)):  # cycle 1: full ladder up to the manager
        _followups(engine, clock, t)
    _reset(engine, clock)
    _notify(engine, clock, at(8, 30))
    for t in (at(10, 20), at(10, 50), at(11, 20), at(11, 50)):
        _followups(engine, clock, t)
    with Session(engine) as s:
        esc = s.scalars(select(Message).where(Message.to_addr == fu_settings().cutover_manager_email,
                                              Message.cycle_id == 2)).one()
    assert esc.body.count("reminder 1 to") == 1  # not cycle 1's reminder as well


def test_process_replies_never_acts_on_an_old_cycles_leftover(mail_env):
    engine, clock, plan = mail_env
    _notify(engine, clock, at(8, 30))
    mock = MockMailProvider(engine, clock)
    mock.inject_inbound(from_addr=T1, subject="Re: [CUT:A] x", body="DONE")  # cycle 1, never processed
    _reset(engine, clock)
    _notify(engine, clock, at(8, 30))
    llm = FakeLLM()
    rep = process_replies(engine, mock, llm, fu_settings(), clock, plan)
    assert rep.processed == [] and llm.calls == []
    with Session(engine) as s:
        assert s.get(Task, "A").status == "Ready - Notified"  # the old DONE did not complete it


def test_simulated_reply_threads_onto_this_cycles_email(mail_env):
    from cutover.adapters.mail_mock import simulate_reply

    engine, clock, _ = mail_env
    _notify(engine, clock, at(8, 30))
    _reset(engine, clock)
    _notify(engine, clock, at(8, 30))
    with Session(engine) as s:
        new_ready = s.scalars(select(Message.message_id).where(Message.direction == "out",
                                                                 Message.cycle_id == 2)).one()
    assert simulate_reply(engine, clock, "A", T1, "DONE").in_reply_to == new_ready


def test_status_page_digest_info_is_for_the_current_cycle(digest_env):
    from cutover.engine.dashboard_email import last_and_next

    engine, clock = digest_env
    clock.dt = at(10, 30)
    send_digest(engine, MockMailProvider(engine, clock), dg_settings(), clock)
    last, nxt = last_and_next(engine, dg_settings(), at(10, 30))
    assert last is not None and nxt > at(10, 30)  # this slot is done in cycle 1
    _reset(engine, clock)
    last, nxt = last_and_next(engine, dg_settings(), at(10, 30))
    assert last is None and nxt <= at(10, 30)  # cycle 2: nothing sent yet, this slot is due


# --- Reset test through the request queue (the agent executes it) ------------------------------


def _lab_settings(tmp_path, **update):
    return fu_settings().model_copy(update={"database_url": f"sqlite:///{tmp_path / 'db.sqlite'}",
                                            "plan_path": str(tmp_path / "plan.xlsx"), **update})


def _lab_request(engine, clock, settings, **params):
    from cutover.engine import control_requests as cr
    from cutover.engine.test_lab import HANDLERS

    cr.enqueue(engine, kind=cr.RESET_TEST, params=params, requested_by="ui:Cutover Manager", clock=clock)
    cr.run_pending(engine, settings, clock, HANDLERS)
    return cr.request_views(engine)[0]


def _cycle(engine) -> int:
    with Session(engine) as s:
        return current_cycle_id(s)


def test_reset_request_is_executed_by_the_agent(mail_env, tmp_path):
    engine, clock, _ = mail_env
    _notify(engine, clock, at(8, 30))
    view = _lab_request(engine, clock, _lab_settings(tmp_path), confirm="RESET")
    assert view.state == "done", view.result
    assert (view.result["old_cycle"], view.result["new_cycle"]) == (1, 2)
    assert (tmp_path / "backups" / view.result["db_backup"]).exists()
    assert (tmp_path / "backups" / view.result["plan_backup"]).exists()
    assert _cycle(engine) == 2
    with Session(engine) as s:
        assert s.get(Task, "A").status == NOT_STARTED
        ev = s.scalars(select(Event).where(Event.event_type == "test_cycle_started")).one()
        assert ev.actor == "agent (requested by ui:Cutover Manager)"


@pytest.mark.parametrize("params", [{}, {"confirm": "reset"}, {"confirm": "yes"}])
def test_reset_request_needs_the_typed_confirmation(mail_env, tmp_path, params):
    engine, clock, _ = mail_env
    view = _lab_request(engine, clock, _lab_settings(tmp_path), **params)
    assert view.state == "refused" and "confirmation" in view.result["reason"]
    assert _cycle(engine) == 1 and not (tmp_path / "backups").exists()


@pytest.mark.parametrize("update, match", [
    ({"mail_provider": "imap_smtp"}, "MAIL_PROVIDER=imap_smtp"),
    ({"chat_provider": "teams"}, "CHAT_PROVIDER=teams"),
    ({"dry_run": False}, "DRY_RUN is false"),
])
def test_reset_request_is_refused_with_real_settings(mail_env, tmp_path, update, match):
    engine, clock, _ = mail_env
    view = _lab_request(engine, clock, _lab_settings(tmp_path, **update), confirm="RESET")
    assert view.state == "refused" and match in view.result["reason"]
    assert _cycle(engine) == 1 and not (tmp_path / "backups").exists()


def test_a_failed_backup_is_recorded_and_the_agent_survives(mail_env, tmp_path, monkeypatch):
    engine, clock, _ = mail_env

    def disk_full(*a, **kw):
        raise SystemExit("disk full")  # what backup_db does; must never stop the agent

    monkeypatch.setattr("cutover.engine.test_lab.backup", disk_full)
    view = _lab_request(engine, clock, _lab_settings(tmp_path), confirm="RESET")
    assert view.state == "failed" and "nothing changed" in view.result["error"]
    assert _cycle(engine) == 1


def test_the_follow_up_ladder_panel_shows_only_this_cycles_steps(mail_env):
    """Phase 10 ladder view + Phase 11 cycles: an old test's reminder is not 'Done' in the new test."""
    from cutover.engine.access import Principal, Role
    from cutover.engine.queries import snapshot
    from cutover.ui.ladder_view import load_ladder

    engine, clock, _ = mail_env
    manager_ = Principal(role=Role.CUTOVER_MANAGER)

    def ladder_states(when):
        with Session(engine) as s:
            row = snapshot(s, manager_, when, fu_settings()).by_id()["A"]
            v = load_ladder(s, manager_, row, when, fu_settings(), paused=False)
        return {x.label: x.state for x in v.steps}

    _notify(engine, clock, at(8, 30))
    _followups(engine, clock, at(10, 20))  # cycle 1: reminder 1 sent
    first = ladder_states(at(10, 25))
    done_label = next(label for label, state in first.items() if state == "Done")
    _reset(engine, clock)
    _notify(engine, clock, at(8, 30))
    assert ladder_states(at(10, 25))[done_label] != "Done"  # cycle 2: not sent yet
