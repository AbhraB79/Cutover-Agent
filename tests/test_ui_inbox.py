"""Smoke test of the Simulated Inbox page (Streamlit AppTest, headless)."""

from datetime import datetime
from pathlib import Path

import pytest
import streamlit as st
from sqlalchemy import select
from sqlalchemy.orm import Session
from streamlit.testing.v1 import AppTest

from cutover.adapters.mail_mock import MockMailProvider
from cutover.adapters.plan_excel import ExcelPlanSource
from cutover.clock import SimulatedClock
from cutover.config import get_settings
from cutover.db import Event, Message, Notification, init_db, make_engine
from cutover.engine.notifier import notify_ready
from cutover.engine.plan_store import run_import
from plan_helpers import write_plan
from ui_helpers import as_viewer, manager

PAGE = str(Path(__file__).resolve().parents[1] / "src" / "cutover" / "ui" / "views" / "inbox.py")
T1 = "tester1@example.com"


@pytest.fixture
def ui_engine(tmp_path, monkeypatch):
    path = write_plan(tmp_path / "p.xlsx", [
        {"Task ID": "A", "Task Name": "Open client", "System Details": "S4", "Cutover Phase": "Tech",
         "Primary Email": T1},
        {"Task ID": "B", "Task Name": "Second", "System Details": "S4", "Cutover Phase": "Tech",
         "Primary Email": T1},
    ])
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'ui.db'}")
    monkeypatch.setenv("ALLOWLIST_EMAILS", T1)
    get_settings.cache_clear()
    st.cache_resource.clear()
    settings = get_settings()
    engine = make_engine(settings.database_url)
    init_db(engine)
    clock = SimulatedClock(engine, settings.tz)
    run_import(engine, ExcelPlanSource(path), settings, clock, actor="test")
    notify_ready(engine, MockMailProvider(engine, clock), settings, clock)
    yield engine
    engine.dispose()
    get_settings.cache_clear()
    st.cache_resource.clear()


def test_inbox_shows_mail_and_sends_reply(ui_engine):
    at = manager(PAGE).run()
    assert not at.exception
    at.selectbox(key="inbox_person").select(T1).run()
    emails = next(d.value for d in at.dataframe if "Subject" in d.value.columns and "Dry run" in d.value.columns)
    assert any("[CUT:A]" in subj for subj in emails["Subject"])  # a table: subjects stay plain text
    assert any(t.value.startswith("Subject: ") for t in at.text)  # one email read as plain text

    at.selectbox(key="reply_task").select("A")
    at.selectbox(key="reply_kind").select("DONE")
    at.text_area(key="reply_text").input("finished at 10:05")
    at.button(key="FormSubmitter:reply_form-Send reply").click().run()
    assert not at.exception
    with Session(ui_engine) as s:
        m = s.scalars(select(Message).where(Message.direction == "in")).one()
    assert m.from_addr == T1 and m.task_id == "A" and m.body.startswith("DONE")
    assert "finished at 10:05" in m.body


def test_resend_reserved_from_inbox(ui_engine):
    with Session(ui_engine) as s, s.begin():
        n = s.scalars(select(Notification).where(Notification.task_id == "B")).one()
        # simulate a crash mid-send: the task status was never changed and the mail never stored
        n.state = "reserved"
        n_id = n.id
        s.execute(Message.__table__.delete().where(Message.task_id == "B"))
    at = manager(PAGE).run()
    assert not at.exception
    assert any("reserved" in w.value for w in at.warning)
    at.text_input(key=f"resend_reason_{n_id}").input("assignee says nothing arrived")
    at.button(key=f"resend_{n_id}").click().run()
    assert not at.exception
    with Session(ui_engine) as s:
        assert s.get(Notification, n_id).state == "sent"
        ev = s.scalars(select(Event).where(Event.event_type == "notification_resend")).one()
    assert ev.actor == "ui:Cutover Manager" and ev.reason == "assignee says nothing arrived"


def test_run_notifier_now_button(ui_engine):
    from cutover.db import Task

    with Session(ui_engine) as s, s.begin():  # a new ready task appears after the fixture's run
        s.add(Task(task_id="C", name="Third", primary_email=T1, status="Not Started",
                   created_utc=datetime(2026, 12, 5), updated_utc=datetime(2026, 12, 5)))
    at = manager(PAGE).run()
    at.button(key="run_notifier").click().run()
    assert not at.exception
    assert any("sent 1" in s.value and "C" in s.value for s in at.success)
    with Session(ui_engine) as s:
        assert s.scalars(select(Message).where(Message.task_id == "C")).one().to_addr == T1
        ev = s.scalars(select(Event).where(Event.event_type == "notifier_run_manual")).one()
    assert ev.actor == "ui:Cutover Manager"


def test_process_replies_now_shows_interpretation(ui_engine, tmp_path, monkeypatch):
    import cutover.adapters.llm as llm_mod
    from cutover.adapters.mail_mock import simulate_reply
    from llm_fakes import FakeLLM, result

    monkeypatch.setenv("PLAN_PATH", str(tmp_path / "p.xlsx"))
    monkeypatch.setenv("CUTOVER_MANAGER_EMAIL", T1)
    get_settings.cache_clear()
    fake = FakeLLM(result("UNCLEAR", 0.9, evidence_quote="WHAT?!", summary="No status given."))
    monkeypatch.setattr(llm_mod, "make_llm_client", lambda _settings: fake)
    clock = SimulatedClock(ui_engine, get_settings().tz)
    simulate_reply(ui_engine, clock, "A", T1, "WHAT?!")

    at = manager(PAGE).run()
    at.button(key="run_replies").click().run()
    assert not at.exception
    assert any("A → HOLD" in s.value and "LLM calls: 1" in s.value for s in at.success)
    [table] = [d.value for d in at.dataframe if "Why" in d.value.columns]  # Interpretation, in progress
    row = table.iloc[0]
    assert (row["Intent"], row["Confidence"], row["Decision"]) == ("UNCLEAR", "0.90", "HOLD")
    assert len(fake.calls) == 1
    with Session(ui_engine) as s:
        ev = s.scalars(select(Event).where(Event.event_type == "replies_run_manual")).one()
    assert ev.actor == "ui:Cutover Manager"


def test_inbox_is_personal_and_buttons_need_the_unlocked_manager(ui_engine):
    """Phase 9 H1: an Assignee sees only their own mail; nobody else gets the write buttons."""
    at = as_viewer(AppTest.from_file(PAGE, default_timeout=30), "Assignee", email=T1, unlocked=True).run()
    assert not at.exception
    assert at.selectbox(key="inbox_person").options == [T1]
    assert not {"Run notifier now", "Process replies now", "Send reply"} & {b.label for b in at.button}
    at = as_viewer(AppTest.from_file(PAGE, default_timeout=30), "Leadership", unlocked=True).run()
    assert not at.exception and not [s for s in at.selectbox if s.key == "inbox_person"]
    assert any("Mailboxes are personal" in i.value for i in at.info)
    at = as_viewer(AppTest.from_file(PAGE, default_timeout=30), "Cutover Manager").run()  # not unlocked
    assert "Run notifier now" not in {b.label for b in at.button}
