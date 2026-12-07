"""Phase 11: Simulated Inbox and Simulated Teams grouped by test cycle (AppTest, headless).
In-progress test first, then old tests with their date; Delete only enqueues, only for the unlocked
Cutover Manager with mock providers and a typed DELETE; role filters still apply in old tests."""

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


def group_order(at) -> list[str]:
    return [m.value for m in at.markdown if m.value.startswith(("**In-progress test**", "**Old test**"))]


def rows(engine) -> int:
    with Session(engine) as s:
        return sum(s.scalar(select(func.count()).select_from(m)) for m in CYCLE_MODELS)


def requests(engine):
    with Session(engine) as s:
        return [(r.kind, r.state, json.loads(r.params_json)) for r in s.scalars(select(ControlRequest))]


# --- Simulated Inbox -------------------------------------------------------------------------------------


def test_inbox_has_exactly_the_two_expanders(two_tests):
    at = run(manager(INBOX))
    section_expanders = [e.label for e in at.expander if not e.label[:2].isdigit()]  # mailbox emails start with a date
    assert section_expanders == ["Interpretation", "Notification"]


def test_inbox_groups_in_progress_first_then_old_with_date(two_tests):
    at = run(manager(INBOX))
    order = group_order(at)
    # Interpretation: in progress, old; Notification: in progress, old
    assert [o.split(" · ")[0] for o in order] == ["**In-progress test**", "**Old test**"] * 2
    assert "cycle 2" in order[0] and "cycle 1" in order[1] and "started 20" in order[1]
    interp = [d.value for d in at.dataframe if "Why" in d.value.columns]
    assert [t["Message id"].tolist() for t in interp] == [["<reply-c2@mock>"], ["<reply-c1@mock>"]]


def test_mailbox_shows_only_the_test_in_progress(two_tests):
    at = run(manager(INBOX))
    at.selectbox(key="inbox_person").select(T1)
    run(at)
    mails = [e.label for e in at.expander if e.label[:2].isdigit()]
    assert len(mails) == 2  # this test's ready emails for A and B, not the old test's two
    assert any("Emails of old tests are kept under Notification" in c.value for c in at.caption)


def test_old_test_emails_and_notifications_follow_the_role_filter(two_tests):
    cm = run(manager(INBOX))
    old_tables = [d.value for d in cm.dataframe if "Recipient" in d.value.columns]
    assert MGR in old_tables[-1]["Recipient"].tolist()  # the Cutover Manager sees the old escalation
    assert any("Body" in d.value.columns for d in cm.dataframe)  # and the old test's emails
    assignee = run(as_viewer(AppTest.from_file(INBOX, default_timeout=30), "Assignee", email=T1))
    for d in assignee.dataframe:
        if "Recipient" in d.value.columns:
            assert MGR not in d.value["Recipient"].tolist()


def test_delete_one_old_test_only_enqueues(two_tests):
    engine = two_tests
    before = rows(engine)
    at = run(manager(INBOX))
    assert at.button(key="inbox_delete_1").disabled  # no confirmation yet
    at.text_input(key="inbox_delete_confirm").input("DELETE")
    run(at)
    at.button(key="inbox_delete_1").click()
    run(at)
    assert requests(engine) == [("delete_old_cycles", "pending", {"confirm": "DELETE", "cycles": [1]})]
    assert rows(engine) == before  # the page deleted nothing itself
    assert any("Deletion requested: waiting for the agent" in c.value for c in at.caption)
    assert "inbox_delete_1" not in {b.key for b in at.button}


def test_delete_all_old_tests(two_tests):
    engine = two_tests
    at = run(manager(INBOX))
    at.text_input(key="inbox_delete_confirm").input("DELETE")
    run(at)
    at.button(key="inbox_delete_all").click()
    run(at)
    assert requests(engine) == [("delete_old_cycles", "pending", {"confirm": "DELETE", "cycles": "all"})]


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


# --- Simulated Teams -------------------------------------------------------------------------------------


def test_teams_has_only_the_notification_expander_grouped_by_test(two_tests):
    at = run(manager(TEAMS))
    assert [e.label for e in at.expander] == ["Notification"]
    order = group_order(at)
    assert [o.split(" · ")[0] for o in order] == ["**In-progress test**", "**Old test**"]
    titles = [m.value.replace("\\", "") for m in at.markdown if "Overdue: Open client" in m.value.replace("\\", "")]
    assert "test 2" in titles[0] and "test 1" in titles[1]  # in progress first
    assert [t.value for t in at.text if t.value.startswith("overdue")] == ["overdue 2", "overdue 1"]


def test_teams_delete_enqueues(two_tests):
    engine = two_tests
    at = run(manager(TEAMS))
    at.text_input(key="teams_delete_confirm").input("DELETE")
    run(at)
    at.button(key="teams_delete_1").click()
    run(at)
    assert requests(engine) == [("delete_old_cycles", "pending", {"confirm": "DELETE", "cycles": [1]})]
