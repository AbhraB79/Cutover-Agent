"""Simulated Inbox and Simulated Teams grouped by test cycle (Phase 11; restyled per leadership
requirements 9 and 10). Two collapsed sections per page; inside each, the In-Progress test first, then
one collapsed Old Test expander per finished cycle (read-only); one "Delete old-test messages
permanently" control (mock only, unlocked Cutover Manager, typed DELETE) that only enqueues."""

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


def sections(at) -> list[str]:
    """Top-level section titles ('**Interpretation** · :gray[...]' -> 'Interpretation')."""
    return [e.label.split("**")[1] for e in at.expander if e.label.startswith("**")]


def olds(at):  # noqa: ANN001, ANN201
    return [e for e in at.expander if e.label.startswith("Old Test")]


def in_progress_labels(at) -> list[str]:
    return [m.value for m in at.markdown if m.value.startswith("**In-Progress test**")]


def rows(engine) -> int:
    with Session(engine) as s:
        return sum(s.scalar(select(func.count()).select_from(m)) for m in CYCLE_MODELS)


def requests(engine):
    with Session(engine) as s:
        return [(r.kind, r.state, json.loads(r.params_json)) for r in s.scalars(select(ControlRequest))]


def interp_ids(frames) -> list[list[str]]:
    return [d.value["Message id"].tolist() for d in frames if "Message id" in d.value.columns]


# --- Simulated Inbox -------------------------------------------------------------------------------------


def test_inbox_has_exactly_two_collapsed_sections(two_tests):
    at = run(manager(INBOX))
    assert sections(at) == ["Interpretation", "Notification"]
    assert all(not e.proto.expanded for e in at.expander)  # sections and old tests start collapsed
    assert not at.main.subheader and not at.main.header  # no other heading on the page (sidebar excluded)


def test_inbox_in_progress_first_then_old_test_per_cycle(two_tests):
    at = run(manager(INBOX))
    labels = in_progress_labels(at)
    assert len(labels) == 2 and all("cycle 2" in x and "started 20" in x for x in labels)
    assert " · 1 · " in labels[0]  # Interpretation: one reply in the test in progress
    old = olds(at)
    assert len(old) == 2 and all("cycle 1" in e.label and "ended 20" in e.label for e in old)
    # the In-Progress table holds only cycle 2; cycle 1 is only inside its Old Test expander
    assert interp_ids(at.dataframe)[0] == ["<reply-c2@mock>"]
    assert interp_ids(old[0].dataframe) == [["<reply-c1@mock>"]]
    assert "<reply-c1@mock>" not in sum(interp_ids(at.dataframe)[:1], [])


def test_mailbox_and_reply_form_only_in_progress(two_tests):
    at = run(manager(INBOX))
    at.selectbox(key="inbox_person").select(T1)
    run(at)
    emails = next(d.value for d in at.dataframe if list(d.value.columns) == ["When (sim)", "Task", "Subject", "Dry run"])
    assert len(emails) == 2  # this test's ready emails for A and B, not the old test's two
    assert {"run_replies", "run_notifier"} <= {b.key for b in at.button}
    assert any(f.key == "reply_form" for f in at.get("form"))
    for e in olds(at):  # old tests are read-only
        assert not e.button and not e.get("form") and not e.text_input


def test_old_test_notifications_follow_the_role_filter(two_tests):
    cm = run(manager(INBOX))
    old_notif = olds(cm)[1]
    assert MGR in old_notif.dataframe[0].value["Recipient"].tolist()  # the Cutover Manager sees the old escalation
    assert any("Body" in d.value.columns for d in old_notif.dataframe)  # and the old test's emails
    assignee = run(as_viewer(AppTest.from_file(INBOX, default_timeout=30), "Assignee", email=T1))
    for d in assignee.dataframe:
        if "Recipient" in d.value.columns:
            assert MGR not in d.value["Recipient"].tolist()


def test_delete_old_test_messages_only_enqueues_all_finished_cycles(two_tests):
    engine = two_tests
    before = rows(engine)
    at = run(manager(INBOX))
    assert at.button(key="inbox_delete_old").label == "Delete old-test messages permanently"
    assert at.button(key="inbox_delete_old").disabled  # no confirmation yet
    at.text_input(key="inbox_delete_confirm").input("DELETE")
    run(at)
    at.button(key="inbox_delete_old").click()
    run(at)
    assert requests(engine) == [("delete_old_cycles", "pending", {"confirm": "DELETE", "cycles": "all"})]
    assert rows(engine) == before  # the page deleted nothing itself
    assert any("Deletion of old tests requested: waiting for the agent" in c.value for c in at.caption)
    assert "inbox_delete_old" not in {b.key for b in at.button}


def test_the_agent_deletes_only_finished_cycles_and_audits_it(two_tests):
    from cutover.db import Event, Message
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
        cycles = {c for (c,) in s.execute(select(Message.cycle_id))}
        ev = s.scalars(select(Event).where(Event.event_type == "test_cycles_deleted")).one()
        interps = {i.message_id for i in s.scalars(select(Interpretation))}
    assert cycles == {2} and interps == {"<reply-c2@mock>"}  # the test in progress is intact
    assert json.loads(ev.after_json)["cycles"] == [1]
    at = run(manager(INBOX))
    assert not olds(at) and any("1 old test(s) deleted" in c.value for c in at.caption)


def _delete_keys(at) -> set[str]:
    return {b.key for b in at.button if (b.key or "").startswith(("inbox_delete", "teams_delete"))}


@pytest.mark.parametrize("page", [INBOX, TEAMS])
def test_delete_is_hidden_for_others_and_for_a_locked_manager(two_tests, page):
    assert _delete_keys(run(as_viewer(AppTest.from_file(page, default_timeout=30), "Leadership", unlocked=True))) == set()
    assert _delete_keys(run(as_viewer(AppTest.from_file(page, default_timeout=30), "Cutover Manager"))) == set()


@pytest.mark.parametrize("page", [INBOX, TEAMS])
def test_delete_is_hidden_with_a_real_provider(two_tests, page, monkeypatch):
    import cutover.ui.old_tests as old_tests

    monkeypatch.setattr(old_tests, "delete_refusal",
                        lambda settings: "a real provider is configured (MAIL_PROVIDER=imap_smtp)")
    at = run(manager(page))
    assert _delete_keys(at) == set()
    assert any("Old tests cannot be deleted here" in c.value for c in at.caption)


def test_delete_is_refused_by_the_engine_with_a_real_mail_provider(two_tests):
    from cutover.engine.test_lab import Refused, delete_old_cycles

    engine = two_tests
    before = rows(engine)
    real = get_settings().model_copy(update={"mail_provider": "imap_smtp"})
    with pytest.raises(Refused, match="real provider"):
        delete_old_cycles(engine, real, cycles="all", actor="test", sim_utc=utcnow_naive())
    assert rows(engine) == before


def test_empty_in_progress_test_says_so_in_one_line(two_tests):
    engine = two_tests
    with Session(engine) as s, s.begin():
        start_new_cycle(s, actor="test", sim_utc=utcnow_naive())  # cycle 3: nothing yet
    at = run(manager(INBOX))
    assert [c.value for c in at.caption].count("No messages in the test in progress yet.") == 2
    assert len(olds(at)) == 4  # cycles 2 and 1, in both sections
    tm = run(manager(TEAMS))
    assert [c.value for c in tm.caption].count("No messages in the test in progress yet.") == 2


def test_many_old_tests_are_combined_into_one_group(two_tests):
    engine = two_tests
    for _ in range(5):
        with Session(engine) as s, s.begin():
            start_new_cycle(s, actor="test", sim_utc=utcnow_naive())
    at = run(manager(INBOX))
    combined = olds(at)
    assert [e.label.split(" · ")[1] for e in combined] == ["6 finished cycles"] * 2


# --- Simulated Teams -------------------------------------------------------------------------------------


def test_teams_has_interpretation_and_notification_grouped_by_test(two_tests):
    at = run(manager(TEAMS))
    assert sections(at) == ["Interpretation", "Notification"]
    assert len(in_progress_labels(at)) == 2
    titles = [m.value.replace("\\", "") for m in at.markdown if "Overdue: Open client" in m.value.replace("\\", "")]
    assert "test 2" in titles[0] and "test 1" in titles[1]  # in progress first, old inside its expander
    notif_old = olds(at)[1]
    assert [t.value for t in notif_old.text if t.value.startswith("overdue")] == ["overdue 1"]
    assert "run_chats" in {b.key for b in at.button} and not any(e.button for e in olds(at))


def test_teams_interpretation_is_for_coordinators_only(two_tests):
    at = run(as_viewer(AppTest.from_file(TEAMS, default_timeout=30), "Assignee", email=T1))
    assert sections(at) == ["Interpretation", "Notification"]
    assert any("shown to the Cutover Manager and Leadership only" in c.value for c in at.caption)
    assert not [d for d in at.dataframe if "Left out" in d.value.columns]
    lead = run(as_viewer(AppTest.from_file(TEAMS, default_timeout=30), "Leadership"))
    assert [d for d in lead.dataframe if "Left out" in d.value.columns]


def test_teams_delete_enqueues(two_tests):
    engine = two_tests
    at = run(manager(TEAMS))
    at.text_input(key="teams_delete_confirm").input("DELETE")
    run(at)
    at.button(key="teams_delete_old").click()
    run(at)
    assert requests(engine) == [("delete_old_cycles", "pending", {"confirm": "DELETE", "cycles": "all"})]
