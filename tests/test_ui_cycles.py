"""Simulated Inbox and Simulated Teams (Cutover Manager only): three collapsed sections each, grouped by test
cycle. Inbox: Reply as this person (form, Process replies, current interpretations) -> In-progress test
notifications (every current-cycle email, one expander each, + notification states) -> Old test notifications
(delete control on top, per-cycle read-only groups). Teams: Chat actions and agent decisions -> In-progress test
chats grouped by task (search box) -> Old test chats. Delete only enqueues; the agent deletes finished cycles."""

import json
from pathlib import Path

import pytest
import streamlit as st
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from streamlit.testing.v1 import AppTest

from cutover.adapters.mail_mock import MockMailProvider
from cutover.adapters.plan_excel import ExcelPlanSource
from cutover.clock import SimulatedClock
from cutover.config import get_settings
from cutover.db import (
    Event,
    Message,
    CYCLE_MODELS,
    ChatPost,
    ControlRequest,
    Interpretation,
    MockChat,
    MockChatMessage,
    Notification,
    init_db,
    make_engine,
    utcnow_naive,
)
from cutover.engine.notifier import notify_ready
from cutover.engine.plan_store import run_import
from cutover.engine.test_lab import start_new_cycle
from plan_helpers import write_plan
from ui_helpers import as_viewer, manager

VIEWS = Path(__file__).resolve().parents[1] / "src" / "cutover" / "ui" / "views"
INBOX, TEAMS = str(VIEWS / "inbox.py"), str(VIEWS / "teams.py")
T1, MGR = "tester1@example.com", "manager@example.com"


@pytest.fixture
def two_tests(tmp_path, monkeypatch):
    """Cycle 1 (old) and cycle 2 (in progress), each with a ready email, an interpretation and a chat."""
    path = write_plan(tmp_path / "p.xlsx", [
        {"Task ID": "A", "Task Name": "Open client", "Primary Email": T1, "Status": "Not Started"},
        {"Task ID": "B", "Task Name": "Second", "Primary Email": T1, "Status": "Not Started"}])
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'ui.db'}")
    monkeypatch.setenv("ALLOWLIST_EMAILS", f"{T1},{MGR}")
    get_settings.cache_clear()
    st.cache_resource.clear()
    settings = get_settings()
    engine = make_engine(settings.database_url)
    init_db(engine)
    clock = SimulatedClock(engine, settings.tz)
    run_import(engine, ExcelPlanSource(path), settings, clock, actor="test")
    for cycle in (1, 2):
        if cycle == 2:
            with Session(engine) as s, s.begin():
                start_new_cycle(s, actor="test", sim_utc=utcnow_naive())
        notify_ready(engine, MockMailProvider(engine, clock), settings, clock)
        now = utcnow_naive()
        with Session(engine) as s, s.begin():
            s.add(Interpretation(message_id=f"<reply-c{cycle}@mock>", task_id="A", sender=T1, decision="progress",
                                 real_utc=now, sim_utc=now))
            s.add(MockChat(chat_id=f"chat-c{cycle}", topic=f"[CUT:A] Overdue: Open client (test {cycle})",
                           members_json=json.dumps([T1]), task_id="A", external_key=f"overdue_chat:c{cycle}:A:0",
                           real_utc=now, sim_utc=now))
            s.add(MockChatMessage(message_id=f"m-c{cycle}", chat_id=f"chat-c{cycle}", body=f"overdue {cycle}",
                                  real_utc=now, sim_utc=now))
            s.add(ChatPost(task_id="A", episode=0, kind="overdue_chat", members_json="[]", state="sent",
                           provider="mock", sim_utc=now, created_utc=now, updated_utc=now))
    with Session(engine) as s, s.begin():  # an old-test notification an Assignee must not see
        s.add(Notification(task_id=None, kind="escalation", recipient=MGR, sequence=99, state="sent",
                           provider="mock", created_utc=utcnow_naive(), updated_utc=utcnow_naive(), cycle_id=1))
    yield engine
    engine.dispose()
    get_settings.cache_clear()
    st.cache_resource.clear()


def run(at):
    at.run()
    assert not at.exception, at.exception
    return at


INBOX_SECTIONS = ["Reply as this person", "In-progress test notifications", "Old test notifications"]
TEAMS_SECTIONS = ["Chat actions and agent decisions", "In-progress test chats", "Old test chats"]


def sections(at) -> list[str]:
    """Top-level section titles ('**Title** · :gray[...]' -> 'Title'), in page order."""
    return [e.label.split("**")[1] for e in at.main.expander if e.label.startswith("**")]


def sec(at, title: str):  # noqa: ANN201
    return next(e for e in at.main.expander if e.label.startswith(f"**{title}**"))


def old_groups(block):  # noqa: ANN001, ANN201
    return [e for e in block.expander if e.label.startswith(("Old Test", "Old Tests"))]


def rows(engine) -> int:
    with Session(engine) as s:
        return sum(s.scalar(select(func.count()).select_from(m)) for m in CYCLE_MODELS)


def requests(engine):
    with Session(engine) as s:
        return [(r.kind, r.state, json.loads(r.params_json)) for r in s.scalars(select(ControlRequest))]


def cycle_of_mail(engine, mail_ids: list[int]) -> set[int]:
    with Session(engine) as s:
        return {s.get(Message, i).cycle_id for i in mail_ids}


def plain(label: str) -> str:
    """Labels holding plan/email text are markdown-escaped by the page; compare without the escapes."""
    return label.replace("\\", "")


def mail_ids(block) -> list[int]:
    return [int(e.key.rsplit("_", 1)[1]) for e in block.expander if (e.key or "").startswith("inbox_mail_")]


# --- access: Cutover Manager only --------------------------------------------------------------------


def test_navigation_lists_the_simulation_pages_only_for_the_cutover_manager():
    from cutover.ui.nav import pages_for

    sim = {"Simulated Inbox", "Simulated Teams", "Test lab"}
    assert sim <= {p.title for p in pages_for("Cutover Manager")}
    for role in ("Leadership", "Workstream Lead", "Assignee", None, "Root"):
        titles = {p.title for p in pages_for(role)}
        assert not sim & titles, role
        assert {"Dashboard", "Chat", "Readiness", "Plan & Validation"} <= titles  # unchanged


@pytest.mark.parametrize("page,name", [(INBOX, "Simulated Inbox"), (TEAMS, "Simulated Teams")])
@pytest.mark.parametrize("who", [{"role": "Leadership"}, {"role": "Workstream Lead", "stream": None},
                                 {"role": "Assignee", "email": T1}, {"role": "Cutover Manager"}])  # last: locked
def test_pages_deny_everyone_but_the_unlocked_cutover_manager(two_tests, page, name, who):
    who = {k: v for k, v in who.items() if v is not None}
    at = run(as_viewer(AppTest.from_file(page, default_timeout=30), who.pop("role"), **who))
    assert any(f"Access denied: the {name} page is for the Cutover Manager only" in e.value for e in at.error)
    assert not at.main.expander and not at.main.dataframe and not at.main.button and not at.main.text_input


# --- Simulated Inbox -------------------------------------------------------------------------------------


def test_inbox_has_three_collapsed_sections_in_order_and_nothing_else(two_tests):
    at = run(manager(INBOX))
    assert sections(at) == INBOX_SECTIONS
    assert all(not e.proto.expanded for e in at.main.expander)
    assert not at.main.subheader and not at.main.header
    assert at.selectbox(key="inbox_person").value == "All recipients"
    assert not [m for m in at.main.markdown if m.value.startswith("**Emails to")]  # the flat list is gone
    assert "cycle 2" in sec(at, "In-progress test notifications").label


def test_reply_form_process_replies_and_current_interpretations_only_in_section_1(two_tests):
    at = run(manager(INBOX))
    s1 = sec(at, "Reply as this person")
    assert [f.key for f in s1.get("form")] == ["reply_form"]
    assert {"run_replies"} <= {b.key for b in s1.button}
    [interp] = [d.value for d in s1.dataframe if "Message id" in d.value.columns]
    assert interp["Message id"].tolist() == ["<reply-c2@mock>"]  # the test in progress only
    for title in INBOX_SECTIONS[1:]:
        other = sec(at, title)
        assert not other.get("form") and "run_replies" not in {b.key for b in other.button}


def test_current_cycle_emails_only_in_section_2(two_tests):
    engine = two_tests
    at = run(manager(INBOX))
    s2 = sec(at, "In-progress test notifications")
    ids = mail_ids(s2)
    assert len(ids) == 2 and cycle_of_mail(engine, ids) == {2}
    groups = [e for e in s2.expander if not (e.key or "").startswith("inbox_mail_")]
    assert [plain(g.label).split(" · ")[0] for g in groups] == ["A", "B"]  # one group per task, natural order
    assert all(plain(e.label).startswith("First notification · ") for e in s2.expander
               if (e.key or "").startswith("inbox_mail_"))
    assert any("[CUT:A]" in t.value for t in s2.text)  # the subject is in the detail, as plain text
    states = next(d.value for d in s2.dataframe if "State" in d.value.columns)
    assert list(states.columns) == ["Task", "Kind", "Recipient", "State", "Reason", "Updated"]
    assert "run_notifier" in {b.key for b in s2.button}


def test_old_emails_only_in_section_3_and_read_only(two_tests):
    at = run(manager(INBOX))
    s3 = sec(at, "Old test notifications")
    [group] = old_groups(s3)
    assert "cycle 1" in group.label and "started 20" in group.label and "ended 20" in group.label
    assert " · 2 · " in group.label  # two old emails
    tasks = group.expander  # section -> cycle -> task: no fourth level
    assert [plain(t.label).split(" · ")[0] for t in tasks] == ["A", "B"] and all(not t.expander for t in tasks)
    assert sum(plain(m.value).startswith("**First notification") for t in tasks for m in t.markdown) == 2
    assert next(d.value for d in group.dataframe if "Message id" in d.value.columns)["Message id"].tolist() == \
        ["<reply-c1@mock>"]
    assert not group.button and not group.get("form") and not group.text_input  # read-only
    assert not mail_ids(sec(at, "Reply as this person")) and not mail_ids(s3)  # email expanders only in section 2


def test_recipient_filter_applies_to_every_section(two_tests):
    at = run(manager(INBOX))
    at.selectbox(key="inbox_person").select(MGR)
    run(at)
    assert mail_ids(sec(at, "In-progress test notifications")) == []
    assert any("No emails in the test in progress yet." == c.value for c in at.caption)
    assert any("No replies in the test in progress yet." == c.value for c in at.caption)
    group = old_groups(sec(at, "Old test notifications"))[0]
    assert " · 0 · " in group.label
    at.selectbox(key="inbox_person").select(T1)
    run(at)
    assert len(mail_ids(sec(at, "In-progress test notifications"))) == 2


def test_delete_all_old_test_notifications_only_enqueues(two_tests):
    engine = two_tests
    before = rows(engine)
    at = run(manager(INBOX))
    s3 = sec(at, "Old test notifications")
    btn = next(b for b in s3.button if b.key == "inbox_delete_old")
    assert btn.label == "Delete all old-test notifications permanently" and btn.disabled
    first = list(s3.children.values())[:2]  # the control sits at the top of the section
    assert [c.type for c in first] == ["text_input", "button"] and first[0].key == "inbox_delete_confirm"
    at.text_input(key="inbox_delete_confirm").input("DELETE")
    run(at)
    at.button(key="inbox_delete_old").click()
    run(at)
    assert requests(engine) == [("delete_old_cycles", "pending", {"confirm": "DELETE", "cycles": "all"})]
    assert rows(engine) == before  # the page deleted nothing itself


def test_the_agent_deletes_only_finished_cycles_audits_it_and_the_empty_state_shows(two_tests):
    from cutover.engine import control_requests as cr
    from cutover.engine.test_lab import HANDLERS

    engine = two_tests
    at = run(manager(INBOX))
    at.text_input(key="inbox_delete_confirm").input("DELETE")
    run(at)
    at.button(key="inbox_delete_old").click()
    run(at)
    settings = get_settings()
    cr.run_pending(engine, settings, SimulatedClock(engine, settings.tz), HANDLERS)
    with Session(engine) as s:
        assert {c for (c,) in s.execute(select(Message.cycle_id))} == {2}  # the test in progress is intact
        ev = s.scalars(select(Event).where(Event.event_type == "test_cycles_deleted")).one()
    assert json.loads(ev.after_json)["cycles"] == [1]
    at = run(manager(INBOX))
    s3 = sec(at, "Old test notifications")
    assert not old_groups(s3) and any(c.value == "No old tests." for c in s3.caption)
    assert any("1 old test(s) deleted" in c.value for c in s3.caption)


@pytest.mark.parametrize("page", [INBOX, TEAMS])
def test_delete_is_hidden_with_a_real_provider(two_tests, page, monkeypatch):
    import cutover.ui.old_tests as old_tests

    monkeypatch.setattr(old_tests, "delete_refusal",
                        lambda settings: "a real provider is configured (MAIL_PROVIDER=imap_smtp)")
    at = run(manager(page))
    assert not [b for b in at.button if (b.key or "").endswith("_delete_old")]
    assert any("Old tests cannot be deleted here" in c.value for c in at.caption)


def test_delete_is_refused_by_the_engine_with_a_real_mail_provider(two_tests):
    from cutover.engine.test_lab import Refused, delete_old_cycles

    engine = two_tests
    before = rows(engine)
    real = get_settings().model_copy(update={"mail_provider": "imap_smtp"})
    with pytest.raises(Refused, match="real provider"):
        delete_old_cycles(engine, real, cycles="all", actor="test", sim_utc=utcnow_naive())
    assert rows(engine) == before


def test_empty_test_in_progress(two_tests):
    engine = two_tests
    with Session(engine) as s, s.begin():
        start_new_cycle(s, actor="test", sim_utc=utcnow_naive())  # cycle 3: nothing yet
    at = run(manager(INBOX))
    captions = [c.value for c in at.caption]
    assert {"No emails in the test in progress yet.", "No replies in the test in progress yet.",
            "No notifications in the test in progress yet."} <= set(captions)
    assert len(old_groups(sec(at, "Old test notifications"))) == 2  # cycles 2 and 1
    tm = run(manager(TEAMS))
    assert {"No chats in the test in progress yet.", "No chat decisions in the test in progress yet."} <= \
        {c.value for c in tm.caption}


def test_many_old_tests_are_combined_into_one_group(two_tests):
    engine = two_tests
    for _ in range(5):
        with Session(engine) as s, s.begin():
            start_new_cycle(s, actor="test", sim_utc=utcnow_naive())
    at = run(manager(INBOX))
    [combined] = old_groups(sec(at, "Old test notifications"))
    assert combined.label.split(" · ")[1] == "6 finished cycles"


# --- Simulated Teams -------------------------------------------------------------------------------------


def _add_chat(engine, cycle: int, chat_id: str, task: str, posts: list[tuple[str, str]]) -> None:  # noqa: ANN001
    from datetime import datetime

    with Session(engine) as s, s.begin():
        first = datetime.fromisoformat(posts[0][0])
        s.add(MockChat(chat_id=chat_id, topic=f"[CUT:{task}] Overdue", members_json=json.dumps([T1]), task_id=task,
                       external_key=f"overdue_chat:{chat_id}", real_utc=first, sim_utc=first, cycle_id=cycle))
        for i, (when, body) in enumerate(posts):
            t = datetime.fromisoformat(when)
            s.add(MockChatMessage(message_id=f"{chat_id}-{i}", chat_id=chat_id, body=body, real_utc=t, sim_utc=t,
                                  cycle_id=cycle))


def test_teams_has_three_sections_in_order(two_tests):
    at = run(manager(TEAMS))
    assert sections(at) == TEAMS_SECTIONS
    assert all(not e.proto.expanded for e in at.main.expander)
    s1 = sec(at, "Chat actions and agent decisions")
    assert "run_chats" in {b.key for b in s1.button}
    assert [d for d in s1.dataframe if "Left out" in d.value.columns]  # agent decisions of the test in progress
    assert "cycle 2" in sec(at, "In-progress test chats").label


def test_teams_groups_chats_by_task_newest_activity_first_thread_oldest_first(two_tests):
    engine = two_tests
    _add_chat(engine, 2, "chat-b", "B", [("2030-01-01T09:00", "b first"), ("2030-01-01T10:00", "b second")])
    at = run(manager(TEAMS))
    s2 = sec(at, "In-progress test chats")
    groups = [e for e in s2.expander if not e.label.startswith("Old")]
    assert [plain(g.label).split(" · ")[0] for g in groups] == ["B", "A"]  # newest activity first
    assert plain(groups[0].label).startswith("B · Second · 2 message(s) · latest 2030-01-01")
    assert [t.value for t in groups[0].text if t.value.startswith("b ")] == ["b first", "b second"]  # oldest first
    assert all(not g.proto.expanded for g in groups)


def test_teams_search_filters_by_task_id_or_name(two_tests):
    engine = two_tests
    _add_chat(engine, 2, "chat-b", "B", [("2030-01-01T09:00", "b first")])
    at = run(manager(TEAMS))
    at.text_input(key="teams_find").input("open client")
    run(at)
    assert [plain(g.label).split(" · ")[0] for g in sec(at, "In-progress test chats").expander] == ["A"]
    at.text_input(key="teams_find").input("zzz")
    run(at)
    assert any(c.value == "No task matches the search." for c in at.caption)


def test_teams_old_chats_grouped_by_task_inside_each_cycle_and_read_only(two_tests):
    at = run(manager(TEAMS))
    s3 = sec(at, "Old test chats")
    [group] = old_groups(s3)
    assert "cycle 1" in group.label and "ended 20" in group.label
    [task] = group.expander
    assert plain(task.label).startswith("A · Open client · 1 message(s)")
    assert [t.value for t in task.text if t.value.startswith("overdue")] == ["overdue 1"]
    assert not group.button and not group.text_input


def test_teams_delete_enqueues(two_tests):
    engine = two_tests
    at = run(manager(TEAMS))
    assert at.button(key="teams_delete_old").label == "Delete all old-test chats permanently"
    at.text_input(key="teams_delete_confirm").input("DELETE")
    run(at)
    at.button(key="teams_delete_old").click()
    run(at)
    assert requests(engine) == [("delete_old_cycles", "pending", {"confirm": "DELETE", "cycles": "all"})]
