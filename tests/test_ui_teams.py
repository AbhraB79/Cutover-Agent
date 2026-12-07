"""Simulated Teams page (FR-14) and the Status page digest controls (FR-13), AppTest."""

from pathlib import Path

import pytest
import streamlit as st
from sqlalchemy import select
from sqlalchemy.orm import Session
from streamlit.testing.v1 import AppTest

from chat_helpers import NOW, T1, T2, T3, build, settings
from cutover.adapters.chat_mock import MockChatProvider
from cutover.config import get_settings
from cutover.db import DashboardDigest, Message
from cutover.engine.access import make_principal
from cutover.engine.overdue_chat import process_overdue_chats
from cutover.engine.queries import chat_posts, visible_chats

from ui_helpers import manager

VIEWS = Path(__file__).resolve().parents[1] / "src" / "cutover" / "ui" / "views"


@pytest.fixture
def ui(tmp_path, monkeypatch):
    engine, ro, clock, _ = build(tmp_path)  # A, C, D, E notified and overdue at NOW (12:00)
    rep = process_overdue_chats(engine, MockChatProvider(engine, clock), settings(), clock)
    assert sorted(rep.posted) == ["A", "C", "D", "E"]
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'db.sqlite'}")
    monkeypatch.setenv("ALLOWLIST_EMAILS", f"{T1},{T2},{T3}")
    monkeypatch.setenv("CUTOVER_MANAGER_EMAIL", T2)
    get_settings.cache_clear()
    st.cache_resource.clear()
    yield engine, ro
    engine.dispose()
    ro.dispose()
    get_settings.cache_clear()
    st.cache_resource.clear()


def tasks_in(views):
    return sorted(v.task_id for v in views)


def test_visible_chats_follow_access_rules(ui):
    _, ro = ui
    with Session(ro) as s:
        def who(role, **kw):
            return make_principal(s, role, **kw)

        assert tasks_in(visible_chats(s, who("Leadership"), NOW.tzinfo)) == ["A", "C", "D", "E"]
        assert tasks_in(visible_chats(s, who("Assignee", email=T1), NOW.tzinfo)) == ["A", "C"]
        # T2 is the Cutover Manager address, so a member of every chat, even outside their tasks
        assert tasks_in(visible_chats(s, who("Assignee", email=T2), NOW.tzinfo)) == ["A", "C", "D", "E"]
        assert tasks_in(visible_chats(s, who("Workstream Lead", stream="HR"), NOW.tzinfo)) == ["E"]
        assert chat_posts(s, who("Assignee", email=T1), NOW.tzinfo) == []
        assert len(chat_posts(s, who("Cutover Manager"), NOW.tzinfo)) == 4


def test_teams_page_is_for_the_cutover_manager_and_shows_plain_text(ui):
    """Simulation testing is Cutover Manager only; the engine-level chat scoping above is unchanged."""
    at = AppTest.from_file(str(VIEWS / "teams.py"), default_timeout=30).run()
    assert not at.exception
    at.selectbox(key="viewer_role_w").select("Assignee").run()
    at.selectbox(key="viewer_email_w").select(T1).run()
    assert any("Access denied: the Simulated Teams page is for the Cutover Manager only" in e.value for e in at.error)
    assert not at.main.expander and not at.main.button
    at = manager(str(VIEWS / "teams.py")).run()
    labels = _task_groups(at)
    assert sorted(x.split(" · ")[0] for x in labels) == ["A", "C", "D", "E"]  # one group per task
    injected = next(x for x in labels if "Payroll check" in x.replace("\\", ""))
    assert "\\<" in injected and "\\>" in injected  # plan text escaped in the label: shown, never markup
    assert any("OVERDUE TASK" in t.value for t in at.text)
    assert any(b.label == "Run overdue chats now" for b in at.button)
    assert [d for d in at.dataframe if "Left out" in d.value.columns]  # agent decisions (section 1)


def _task_groups(at) -> list[str]:
    """One expander per task inside "In-progress test chats" (label: task ID · name · count · latest)."""
    sec = next(e for e in at.main.expander if e.label.startswith("**In-progress test chats**"))
    return [e.label for e in sec.expander]


def test_status_page_send_now_only_for_cutover_manager(ui):
    engine, _ = ui
    at = AppTest.from_file(str(VIEWS / "status.py"), default_timeout=30).run()
    assert not at.exception
    assert not any(b.label == "Send dashboard email now" for b in at.button)  # default viewer: Assignee
    assert "Configuration (secrets masked)" not in [h.value for h in at.subheader]
    at.selectbox(key="viewer_role_w").select("Cutover Manager").run()  # chosen but not unlocked
    assert not any(b.label == "Send dashboard email now" for b in at.button)
    at = manager(str(VIEWS / "status.py")).run()
    at.button(key="send_digest").click().run()
    assert not at.exception
    with Session(engine) as s:
        d = s.scalars(select(DashboardDigest)).one()
        sent = s.scalars(select(Message).where(Message.to_addr == T2, Message.task_id.is_(None))).all()
    assert d.trigger == "manual" and len(sent) == 1
    with Session(engine) as s:
        from cutover.db import Event
        ev = s.scalars(select(Event).where(Event.event_type == "dashboard_digest_created")).one()
    assert ev.actor == "ui:Cutover Manager"
