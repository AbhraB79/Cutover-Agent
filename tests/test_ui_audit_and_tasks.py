"""UI fixes: Readiness "All tasks" tab and the Audit log page (AppTest, role-scoped)."""

from pathlib import Path

import pytest
import streamlit as st
from sqlalchemy.orm import Session
from streamlit.testing.v1 import AppTest

from chat_helpers import T1, T3, build
from cutover.config import get_settings
from cutover.db import record_event
from ui_helpers import as_viewer

VIEWS = Path(__file__).resolve().parents[1] / "src" / "cutover" / "ui" / "views"
READINESS, AUDIT = str(VIEWS / "readiness.py"), str(VIEWS / "audit.py")
APP = str(VIEWS.parent / "app.py")


@pytest.fixture
def ui(tmp_path, monkeypatch):
    engine, ro, clock, plan = build(tmp_path)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'db.sqlite'}")
    monkeypatch.setenv("ALLOWLIST_EMAILS", f"{T1},{T3}")
    get_settings.cache_clear()
    st.cache_resource.clear()
    yield engine
    engine.dispose()
    ro.dispose()
    get_settings.cache_clear()
    st.cache_resource.clear()


def page(path, role, **who):
    # Phase 10b: the Cutover Manager viewer needs the admin password
    return as_viewer(AppTest.from_file(path, default_timeout=30), role, unlocked=role == "Cutover Manager",
                     **who).run()


def all_tasks(at):
    """The first dataframe on the Readiness page is the All tasks table."""
    return at.dataframe[0].value


# --- Readiness: All tasks ---------------------------------------------------------------------


def test_all_tasks_tab_shows_every_visible_task_with_statuses(ui):
    at = page(READINESS, "Cutover Manager")
    assert not at.exception and at.tabs[0].label == "All tasks"
    df = all_tasks(at)
    assert list(df.columns) == ["Task ID", "Name", "Stream", "Assignee", "Status", "Planned start", "Planned end",
                                "Last notification", "Next follow-up"]
    assert set(df["Task ID"]) == {"A", "B", "C", "D", "E"}
    assert set(df["Status"]) == {"Ready - Notified", "Not Started"}
    assert df.set_index("Task ID").loc["A", "Last notification"] != "-"


@pytest.mark.parametrize(("who", "expected"), [
    ({"role": "Assignee", "email": T1}, {"A", "C"}),           # primary of A, backup of C
    ({"role": "Workstream Lead", "stream": "Finance"}, {"B", "C", "D"}),
    ({"role": "Leadership"}, {"A", "B", "C", "D", "E"}),
])
def test_all_tasks_is_role_scoped(ui, who, expected):
    role = who.pop("role")
    at = page(READINESS, role, **who)
    assert not at.exception and set(all_tasks(at)["Task ID"]) == expected


def test_all_tasks_filters(ui):
    at = page(READINESS, "Cutover Manager")
    at.multiselect(key="all_status").set_value(["Not Started"]).run()
    assert set(all_tasks(at)["Status"]) == {"Not Started"}
    at.multiselect(key="all_status").set_value([]).run()
    at.multiselect(key="all_stream").set_value(["HR"]).run()
    assert set(all_tasks(at)["Task ID"]) == {"E"}


# --- Audit log -----------------------------------------------------------------------------------


@pytest.mark.parametrize("role", ["Cutover Manager", "Leadership"])
def test_audit_log_for_coordinators(ui, role):
    at = page(AUDIT, role)
    assert not at.exception and at.dataframe
    df = at.dataframe[0].value
    assert list(df.columns) == ["Time (simulated)", "Recorded (real)", "Task ID", "Event type", "Actor", "Detail"]
    assert "notification_sent" in set(df["Event type"])


@pytest.mark.parametrize("who", [{"role": "Assignee", "email": T1}, {"role": "Workstream Lead", "stream": "Basis"}])
def test_audit_log_refused_for_other_roles(ui, who):
    role = who.pop("role")
    at = page(AUDIT, role, **who)
    assert not at.exception and not at.dataframe
    assert any("Cutover Manager and Leadership only" in i.value for i in at.info)


def test_audit_log_task_filter_and_no_text_or_addresses(ui):
    from datetime import datetime

    with Session(ui) as s, s.begin():
        record_event(s, actor="agent", event_type="plan_update_failed", sim_utc=datetime(2026, 12, 5, 6),
                     entity_type="task", entity_id="C", after={"comments": "PRIVATE NOTE", "status": "Blocked"},
                     reason=f"reply from {T3} could not be written")
    at = page(AUDIT, "Cutover Manager")
    at.selectbox(key="audit_task").set_value("C").run()
    df = at.dataframe[0].value
    assert set(df["Task ID"]) == {"C"} and "plan_update_failed" in set(df["Event type"])
    text = df.to_string()
    assert "PRIVATE NOTE" not in text and T3 not in text and "te****@example.com" in text


def test_app_router_lists_audit_page(ui):
    at = AppTest.from_file(APP, default_timeout=30).run()
    assert not at.exception
    from cutover.ui.nav import pages_for  # Phase 10: the page list moved from app.py to ui/nav.py

    assert "views/audit.py" in {p.path for p in pages_for("Leadership")}
