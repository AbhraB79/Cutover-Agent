"""Simulated Inbox emails grouped by task (shared ui/task_groups with Simulated Teams).

General (emails with no task) first, then one group per task in natural task-ID order; inside a
task, emails and replies oldest first, labelled by kind and sequence; old cycles grouped the same
way (plain list inside a task: no fourth nesting level); recipient filter and search."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest
import streamlit as st
from sqlalchemy.orm import Session
from streamlit.testing.v1 import AppTest

from cutover.adapters.plan_excel import ExcelPlanSource
from cutover.clock import SimulatedClock
from cutover.config import get_settings
from cutover.db import Followup, Message, Notification, init_db, make_engine, utcnow_naive
from cutover.engine.plan_store import run_import
from cutover.engine.test_lab import start_new_cycle
from cutover.ui.inbox_mail import mail_label
from cutover.ui.task_groups import group_by_task, natural_key, without_task
from plan_helpers import write_plan
from ui_helpers import as_viewer, manager

PAGE = str(Path(__file__).resolve().parents[1] / "src" / "cutover" / "ui" / "views" / "inbox.py")
T1, MGR = "tester1@example.com", "manager@example.com"
T0 = datetime(2026, 12, 5, 4, 0)  # naive UTC (simulated)


# --- pure helpers -------------------------------------------------------------------------------------


def test_natural_task_id_order():
    ids = ["TS-LEG-010", "ts-leg-003", "TS-LEG-002", "TS-LEG-1", "TS-ABC-020", "ts-abc-3", "PLAIN"]
    assert sorted(ids, key=natural_key) == ["PLAIN", "ts-abc-3", "TS-ABC-020", "TS-LEG-1", "TS-LEG-002",
                                            "ts-leg-003", "TS-LEG-010"]


def test_group_by_task_orders_groups_and_items_and_filters():
    items = [("TS-LEG-010", T0 + timedelta(minutes=5)), ("TS-LEG-002", T0 + timedelta(minutes=9)),
             ("TS-LEG-010", T0), (None, T0)]
    kw = dict(task_of=lambda i: i[0], time_of=lambda i: i[1], names={"TS-LEG-002": "Lock users"})
    natural = group_by_task(items, **kw)
    assert [g.task_id for g in natural] == ["TS-LEG-002", "TS-LEG-010"]
    assert [t for _, t in natural[1].items] == [T0, T0 + timedelta(minutes=5)]  # oldest first
    assert [g.task_id for g in group_by_task(items, **kw, order="newest")] == ["TS-LEG-002", "TS-LEG-010"]
    assert [g.task_id for g in group_by_task(items, **kw, query="lock")] == ["TS-LEG-002"]  # by name
    assert [g.task_id for g in group_by_task(items, **kw, query="leg-01")] == ["TS-LEG-010"]  # by ID
    assert without_task(items, task_of=kw["task_of"], time_of=kw["time_of"]) == [(None, T0)]


@pytest.mark.parametrize("args,label", [
    (("out", "ready"), "First notification"),
    (("out", "reminder"), "Reminder 2"),
    (("out", "backup_escalation"), "Backup escalation"),
    (("out", "workstream_lead_escalation"), "Workstream Lead escalation"),
    (("out", "manager_escalation"), "Cutover Manager escalation"),
    (("out", "leadership_escalation"), "Leadership escalation"),
    (("out", "dashboard_digest"), "Dashboard digest"),
    (("out", "teams_unauthorised"), "Teams reply from a non-member"),
    (("out", "something_new"), "something_new"),  # never guessed
    (("in", None), "Reply from tester1@example.com"),
])
def test_mail_labels(args, label):
    assert mail_label(*args, reminder_number=2, sender=T1) == label


# --- the page --------------------------------------------------------------------------------------------


def _mail(s, n, task, kind, to, minutes, *, cycle, direction="out", sequence=1):  # noqa: ANN001
    when = T0 + timedelta(minutes=minutes)
    mid = f"<{cycle}-{n}@mock>"
    s.add(Message(direction=direction, provider="mock", message_id=mid, from_addr=T1 if direction == "in" else
                  "agent@mock", to_addr=to, subject=f"[CUT:{task}] {kind or 'reply'} {n}" if task else f"digest {n}",
                  body=f"body {n}", task_id=task, real_utc=when, sim_utc=when, cycle_id=cycle))
    if direction == "out":
        s.add(Notification(task_id=task, kind=kind, recipient=to, sequence=sequence, state="sent", provider="mock",
                           message_id=mid, created_utc=when, updated_utc=when, cycle_id=cycle))


@pytest.fixture
def mailbox(tmp_path, monkeypatch):
    path = write_plan(tmp_path / "p.xlsx", [
        {"Task ID": tid, "Task Name": name, "Primary Email": T1, "Status": "Not Started"}
        for tid, name in (("TS-LEG-010", "Load legacy"), ("TS-LEG-002", "Lock users"), ("ts-leg-003", "Back up"))])
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'ui.db'}")
    monkeypatch.setenv("ALLOWLIST_EMAILS", f"{T1},{MGR}")
    get_settings.cache_clear()
    st.cache_resource.clear()
    settings = get_settings()
    engine = make_engine(settings.database_url)
    init_db(engine)
    run_import(engine, ExcelPlanSource(path), settings, SimulatedClock(engine, settings.tz), actor="test")
    with Session(engine) as s, s.begin():  # cycle 1: will be the old test
        _mail(s, 1, "TS-LEG-002", "ready", T1, 0, cycle=1)
        start_new_cycle(s, actor="test", sim_utc=utcnow_naive())  # cycle 2: in progress
    with Session(engine) as s, s.begin():
        for fid, number in ((101, 1), (102, 2)):
            s.add(Followup(id=fid, task_id="TS-LEG-010", episode=0, step="reminder", number=number,
                           due_sim_utc=T0, fired_sim_utc=T0, outcome="sent", real_utc=T0, cycle_id=2))
        _mail(s, 1, "TS-LEG-010", "ready", T1, 0, cycle=2)
        _mail(s, 2, "TS-LEG-010", "reminder", T1, 30, cycle=2, sequence=101)
        _mail(s, 3, "TS-LEG-010", None, None, 40, cycle=2, direction="in")  # the assignee's reply
        _mail(s, 4, "TS-LEG-010", "reminder", T1, 60, cycle=2, sequence=102)
        _mail(s, 5, "TS-LEG-010", "backup_escalation", MGR, 90, cycle=2)
        _mail(s, 6, "TS-LEG-002", "ready", T1, 5, cycle=2)
        _mail(s, 7, "ts-leg-003", "ready", T1, 10, cycle=2)
        _mail(s, 8, "ts-leg-003", "teams_unauthorised", MGR, 20, cycle=2)  # has the thread's task
        _mail(s, 9, None, "dashboard_digest", MGR, 15, cycle=2)  # no task -> General
    yield engine
    engine.dispose()
    get_settings.cache_clear()
    st.cache_resource.clear()


def run(at):  # noqa: ANN001, ANN201
    at.run()
    assert not at.exception, at.exception
    return at


def plain(label: str) -> str:
    return label.replace("\\", "")


def section(at, title: str):  # noqa: ANN001, ANN201
    return next(e for e in at.main.expander if e.label.startswith(f"**{title}**"))


def groups(block) -> list:  # noqa: ANN001
    return [e for e in block.expander if not (e.key or "").startswith("inbox_mail_")]


def emails(group) -> list[str]:  # noqa: ANN001
    return [plain(e.label).split(" · ")[0] for e in group.expander]


def test_general_first_then_tasks_in_natural_order(mailbox):
    at = run(manager(PAGE))
    s2 = section(at, "In-progress test notifications")
    assert [plain(g.label).split(" · ")[0] for g in groups(s2)] == ["General (not task-specific)", "TS-LEG-002",
                                                                     "ts-leg-003", "TS-LEG-010"]
    assert "· 9" in s2.label  # the header counts every email and reply of the cycle


def test_emails_inside_a_task_are_oldest_first_with_kind_and_sequence(mailbox):
    at = run(manager(PAGE))
    leg10 = next(g for g in groups(section(at, "In-progress test notifications")) if "TS-LEG-010" in plain(g.label))
    assert emails(leg10) == ["First notification", "Reminder 1", f"Reply from {T1}", "Reminder 2",
                             "Backup escalation"]
    title = plain(leg10.label)
    assert title.startswith("TS-LEG-010 · Load legacy · 5 email(s) · latest: Backup escalation at ")
    first = leg10.expander[0]
    assert all(not e.proto.expanded for e in leg10.expander)
    assert any("state sent" in plain(c.value) for c in first.caption)
    assert any(t.value.startswith("Subject: [CUT:TS-LEG-010]") for t in first.text)


def test_only_emails_without_a_task_are_general(mailbox):
    at = run(manager(PAGE))
    s2 = section(at, "In-progress test notifications")
    general = next(g for g in groups(s2) if "General" in plain(g.label))
    assert emails(general) == ["Dashboard digest"]
    leg3 = next(g for g in groups(s2) if "ts-leg-003" in plain(g.label))
    assert emails(leg3) == ["First notification", "Teams reply from a non-member"]  # under the thread's task


def test_old_cycle_grouped_the_same_way_and_never_in_progress(mailbox):
    at = run(manager(PAGE))
    leg2_now = next(g for g in groups(section(at, "In-progress test notifications")) if "TS-LEG-002" in plain(g.label))
    assert "1 email(s)" in plain(leg2_now.label)  # cycle 2 only
    old = next(e for e in section(at, "Old test notifications").expander if e.label.startswith("Old Test"))
    [task] = old.expander
    assert plain(task.label).startswith("TS-LEG-002 · Lock users · 1 email(s)") and not task.expander
    assert any(plain(m.value).startswith("**First notification") for m in task.markdown)


def test_recipient_filter_and_search(mailbox):
    at = run(manager(PAGE))
    at.selectbox(key="inbox_person").select(MGR)
    run(at)
    s2 = section(at, "In-progress test notifications")
    assert [plain(g.label).split(" · ")[0] for g in groups(s2)] == ["General (not task-specific)", "ts-leg-003",
                                                                     "TS-LEG-010"]
    at.selectbox(key="inbox_person").select("All recipients")
    at.text_input(key="inbox_find").input("leg-01")
    run(at)
    assert [plain(g.label).split(" · ")[0] for g in groups(section(at, "In-progress test notifications"))] == \
        ["TS-LEG-010"]
    at.text_input(key="inbox_find").input("lock users")
    run(at)
    assert [plain(g.label).split(" · ")[0] for g in groups(section(at, "In-progress test notifications"))] == \
        ["TS-LEG-002"]
    old = next(e for e in section(at, "Old test notifications").expander if e.label.startswith("Old Test"))
    assert [plain(t.label).split(" · ")[0] for t in old.expander] == ["TS-LEG-002"]  # search applies to old too
    at.text_input(key="inbox_find").input("zzz")
    run(at)
    assert any(c.value == "No task matches the search." for c in at.caption)


def test_empty_test_in_progress(mailbox):
    with Session(mailbox) as s, s.begin():
        start_new_cycle(s, actor="test", sim_utc=utcnow_naive())
    at = run(manager(PAGE))
    s2 = section(at, "In-progress test notifications")
    assert not groups(s2) and any(c.value == "No emails in the test in progress yet." for c in s2.caption)


@pytest.mark.parametrize("role,kw", [("Leadership", {}), ("Assignee", {"email": T1}), ("Cutover Manager", {})])
def test_role_access_unchanged(mailbox, role, kw):
    at = run(as_viewer(AppTest.from_file(PAGE, default_timeout=30), role, **kw))  # the manager is not unlocked
    assert any("Access denied" in e.value for e in at.error) and not at.main.expander
