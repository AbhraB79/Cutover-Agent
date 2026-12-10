"""Phase 14 readiness categories: one shared classification, each task in exactly one category,
identical labels everywhere. Classification only: what the agent emails is unchanged."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import streamlit as st
from sqlalchemy import select
from sqlalchemy.orm import Session
from streamlit.testing.v1 import AppTest

from chat_helpers import NOW, T1, build, settings
from cutover.adapters.mail_mock import MockMailProvider
from cutover.config import get_settings
from cutover.db import Message, Task
from cutover.engine.access import make_principal
from cutover.engine.categories import (
    DESCRIPTION,
    DUE_NEXT_TICK,
    LABEL,
    ORDER,
    OVERDUE_DESCRIPTION,
    QUARANTINE_REASON,
    Category,
    classify,
)
from cutover.engine.chat import STATUS_GROUPS, TOOLS, ToolBox
from cutover.engine.dashboard_email import render as render_digest
from cutover.engine.notifier import notify_ready
from cutover.engine.queries import kpis, snapshot, work_rows
from cutover.engine.readiness import TaskView, evaluate
from cutover.engine.task_repo import load_task_views
from ui_helpers import as_viewer, manager

TZ = ZoneInfo("Asia/Kolkata")
T0 = datetime(2026, 12, 5, 8, 0, tzinfo=TZ)
VIEWS = Path(__file__).resolve().parents[1] / "src" / "cutover" / "ui" / "views"


def tv(tid="X", status="Not Started", preds=(), email="a@x.com", start=None, quarantined=False):  # noqa: ANN001, ANN201
    return TaskView(tid, status=status, predecessors=tuple(preds), primary_email=email, planned_start=start,
                    quarantined=quarantined)


# --- the rules (pure) -----------------------------------------------------------------------------------


@pytest.mark.parametrize("task,paused,category,note", [
    (tv(status="Completed"), False, Category.COMPLETED, ""),
    (tv(status="Ready - Notified"), False, Category.READY_NOTIFIED, ""),
    (tv(status="In Progress"), False, Category.READY_NOTIFIED, ""),  # in progress is part of Ready - Notified
    (tv(), False, Category.READY_NOTIFIED, DUE_NEXT_TICK),  # ready, not emailed yet (one tick)
    (tv(status="Blocked"), False, Category.BLOCKED, ""),
    (tv(status="On Hold - Manager"), False, Category.BLOCKED, ""),
    (tv(quarantined=True), False, Category.BLOCKED, QUARANTINE_REASON),
    (tv(status="Ready - Notified", quarantined=True), False, Category.BLOCKED, QUARANTINE_REASON),
    (tv(status="weird"), False, Category.BLOCKED, "Unknown status 'weird': set a valid status"),
    (tv(preds=("P",)), False, Category.WAITING, "waiting on P"),
    (tv(start=T0 + timedelta(hours=2)), False, Category.WAITING, "planned start 2026-12-05 10:00 not reached"),
    (tv(preds=("P",)), True, Category.WAITING, "waiting on P"),  # waiting beats pause
    (tv(email=None), False, Category.UNASSIGNED, "no primary email"),
    (tv(), True, Category.HELD, ""),
    (tv(email=None), True, Category.HELD, ""),  # pause wins, as in engine.readiness
])
def test_each_rule(task, paused, category, note):
    tasks = {"P": tv("P", status="In Progress"), task.task_id: task}
    c = classify(task, tasks, T0, paused)
    assert (c.category, c.note) == (category, note)


def test_waiting_ends_when_the_predecessor_completes():
    task = tv(preds=("P",))
    assert classify(task, {"P": tv("P", status="Completed"), "X": task}, T0, False).category == Category.READY_NOTIFIED


# --- one category per task, totals add up ----------------------------------------------------------------


@pytest.fixture
def env(tmp_path):
    engine, ro, clock, plan = build(tmp_path)
    yield engine, ro, clock, plan
    engine.dispose()
    ro.dispose()


def snap(ro, role="Leadership", now=NOW, **who):  # noqa: ANN001, ANN003, ANN201
    with Session(ro) as s:
        return snapshot(s, make_principal(s, role, **who), now, settings())


def test_the_six_categories_add_up_to_the_total(env):
    engine, ro, clock, plan = env
    from cutover.engine.task_repo import override_status

    override_status(engine, plan, "C", "On Hold - Manager", "unclear reply", actor="m", clock=clock, settings=settings())
    override_status(engine, plan, "D", "Blocked", "interface down", actor="m", clock=clock, settings=settings())
    override_status(engine, plan, "E", "Completed", "done", actor="m", clock=clock, settings=settings())
    rows = snap(ro).rows
    k = kpis(rows)
    assert sum(k[str(c)] for c in ORDER) == k["total"] == len(work_rows(rows)) == 5
    by = {r.task_id: r.group for r in rows}
    assert by == {"A": Category.READY_NOTIFIED, "B": Category.WAITING, "C": Category.BLOCKED,
                  "D": Category.BLOCKED, "E": Category.COMPLETED}  # Blocked holds both statuses
    assert k["overdue"] >= 1  # the overlay may hold tasks of any category


def test_auto_summary_tasks_are_not_counted(tmp_path):
    from cutover.adapters.plan_excel import make_plan_source
    from cutover.config import Settings
    from cutover.db import init_db, make_engine
    from cutover.engine.plan_store import run_import
    from plan_helpers import SUMMARY_HEADERS, FixedClock, auto_parent_plan, write_plan

    path = write_plan(tmp_path / "p.xlsx", auto_parent_plan(3), headers=SUMMARY_HEADERS)
    cfg = Settings(database_url=f"sqlite:///{tmp_path / 'db.sqlite'}", plan_path=str(path))
    engine = make_engine(cfg.database_url)
    init_db(engine)
    run_import(engine, make_plan_source(cfg), cfg, FixedClock(NOW), actor="test")
    with Session(engine) as s:
        rows = snapshot(s, make_principal(s, "Cutover Manager"), NOW, cfg).rows
        plan_total = len(list(s.scalars(select(Task))))
    k = kpis(rows)
    assert plan_total == 5 and k["total"] == 4  # P is an Auto summary task
    assert sum(k[str(c)] for c in ORDER) == plan_total - 1
    engine.dispose()


def test_notifier_behaviour_is_unchanged(env):
    """The categories never decide emails: notify_ready still sends exactly evaluate().ready."""
    engine, ro, clock, _ = env
    clock.dt = NOW + timedelta(days=1)
    with Session(engine) as s:
        expected = {t.task_id for t in evaluate(load_task_views(s, TZ, settings()), clock.dt, paused=False).ready}
    with Session(engine) as s:
        before = set(s.scalars(select(Message.task_id).where(Message.direction == "out")))
    rep = notify_ready(engine, MockMailProvider(engine, clock), settings(), clock)
    assert set(rep.sent) | set(rep.dry_run) == expected
    with Session(engine) as s:
        after = set(s.scalars(select(Message.task_id).where(Message.direction == "out")))
    assert after - before <= expected


# --- identical labels everywhere -----------------------------------------------------------------------


def test_chat_tools_use_the_categories(env):
    _, ro, _, _ = env
    assert list(STATUS_GROUPS) == [*(str(c) for c in ORDER), "overdue", "all"]
    desc = next(t for t in TOOLS if t["name"] == "list_tasks")["description"]
    assert all(LABEL[c] in desc and DESCRIPTION[c] in desc for c in ORDER) and OVERDUE_DESCRIPTION in desc
    box = ToolBox(snap(ro), settings())
    from cutover.adapters.llm import ToolCall
    import json

    out = json.loads(box.execute(ToolCall("1", "list_tasks", {"status_group": "waiting", "phase": None,
                                                              "stream": None, "limit": 10}))[0])["data"]
    assert [t["task_id"] for t in out["tasks"]] == ["B"] and out["tasks"][0]["category"] == "Waiting"
    assert out["tasks"][0]["category_note"] == "waiting on A"


def test_digest_email_lists_every_category(env):
    _, ro, _, _ = env
    _, body = render_digest(snap(ro, role="Cutover Manager"), settings())
    for c in ORDER:
        assert f"  {LABEL[c]}:" in body
    assert "Ready:" not in body.replace("Ready - Notified:", "")


@pytest.fixture
def ui(tmp_path, monkeypatch):
    engine, ro, _, _ = build(tmp_path)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'db.sqlite'}")
    get_settings.cache_clear()
    st.cache_resource.clear()
    yield engine
    engine.dispose()
    ro.dispose()
    get_settings.cache_clear()
    st.cache_resource.clear()


def test_readiness_tabs_descriptions_tiles_and_timezone(ui):
    at = manager(str(VIEWS / "readiness.py")).run()
    assert not at.exception
    labels = [t.label for t in at.tabs]
    assert labels[:7] == [*(LABEL[c] for c in ORDER), "Overdue"] and "Ready" not in labels
    for tab in at.tabs[:6]:  # the one-line description directly under the tab title
        c = next(c for c in ORDER if LABEL[c] == tab.label)
        assert tab.caption[0].value == DESCRIPTION[c]
    assert at.tabs[6].caption[0].value == OVERDUE_DESCRIPTION
    tiles = {m.label: m for m in at.metric}
    for c in ORDER:
        assert tiles[LABEL[c]].proto.help == DESCRIPTION[c]  # tile tooltip
    assert tiles["Overdue"].proto.help == OVERDUE_DESCRIPTION
    waiting = at.tabs[1].dataframe[0].value
    assert waiting["Task ID"].tolist() == ["B"] and waiting["Why waiting"].tolist() == ["waiting on A"]
    footer = next(c.value for c in at.caption if c.value.startswith("Evaluated at"))
    assert "UTC" not in footer and f"({get_settings().timezone})" in footer
    assert any("Status values" in e.label for e in at.expander)


def test_dashboard_tiles_use_the_same_labels(ui):
    at = as_viewer(AppTest.from_file(str(VIEWS / "dashboard.py"), default_timeout=30), "Leadership").run()
    assert not at.exception
    # Phase 16: the header legend (one entry per category, zeros included) replaced the category tiles
    legend = [m for m in at.markdown if m.value.startswith('<span class="cut-swatch')]
    assert len(legend) == len(ORDER)
    for m, c in zip(legend, ORDER, strict=True):
        assert f"{LABEL[c]} **" in m.value and m.proto.help == DESCRIPTION[c]
    text = " ".join(m.value for m in legend)
    assert " Ready **" not in text and "On hold" not in text and "In progress" not in text


@pytest.mark.parametrize("role,who,sees", [("Leadership", {}, True), ("Workstream Lead", {"stream": "Finance"}, False),
                                           ("Assignee", {"email": T1}, False)])
def test_summary_tab_is_for_coordinators_only(ui, role, who, sees):
    at = as_viewer(AppTest.from_file(str(VIEWS / "readiness.py"), default_timeout=30), role, **who).run()
    assert not at.exception and ("Summary tasks" in [t.label for t in at.tabs]) is sees


def test_blocked_tab_shows_status_and_reason(ui):
    from cutover.clock import SimulatedClock
    from cutover.engine.task_repo import override_status

    engine = ui
    clock = SimulatedClock(engine, get_settings().tz)
    override_status(engine, None, "C", "On Hold - Manager", "unclear reply", actor="m", clock=clock, settings=settings())
    with Session(engine) as s, s.begin():
        s.get(Task, "D").quarantined = True
    at = manager(str(VIEWS / "readiness.py")).run()
    blocked = next(t for t in at.tabs if t.label == "Blocked").dataframe[0].value.set_index("Task ID")
    assert blocked.loc["C", "Status"] == "On Hold - Manager" and blocked.loc["C", "Reason"] == "unclear reply"
    assert blocked.loc["D", "Reason"] == QUARANTINE_REASON
