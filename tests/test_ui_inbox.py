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
    mails = [e for e in at.expander if (e.key or "").startswith("inbox_mail_")]  # In-progress test notifications
    assert mails and all(e.label.replace("\\", "").startswith("First notification") for e in mails)
    assert any("[CUT:A]" in t.value for t in at.text)  # subject shown as plain text in the email detail
    at.selectbox(key="reply_from").select(T1)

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


def test_inbox_is_for_the_unlocked_cutover_manager_only(ui_engine):
    """Simulation testing is Cutover Manager only (replaces the Phase 9 per-mailbox filtering)."""
    for role, kw in (("Assignee", {"email": T1}), ("Leadership", {}), ("Workstream Lead", {}),
                     ("Cutover Manager", {})):  # the last one is not unlocked
        at = as_viewer(AppTest.from_file(PAGE, default_timeout=30), role, unlocked=role != "Cutover Manager",
                       **kw).run()
        assert not at.exception
        assert any("Access denied: the Simulated Inbox page is for the Cutover Manager only" in e.value
                   for e in at.error), role
        assert not at.main.expander and not at.main.button and not at.main.selectbox
    at = manager(PAGE).run()
    assert {"Run notifier now", "Process replies now", "Send reply"} <= {b.label for b in at.button}
