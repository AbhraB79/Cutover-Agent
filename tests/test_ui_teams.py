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


def test_teams_page_scopes_and_shows_plain_text(ui):
    at = AppTest.from_file(str(VIEWS / "teams.py"), default_timeout=30).run()
    assert not at.exception
    at.selectbox(key="viewer_role_w").select("Assignee").run()
    at.selectbox(key="viewer_email_w").select(T1).run()
    assert [e.label.split("**")[1] for e in at.expander if e.label.startswith("**")] == \
        ["Interpretation", "Notification"]  # requirement 10: two sections, chats grouped by test
    labels = _chat_titles(at)
    assert len(labels) == 2 and any("Open client" in x for x in labels)
    assert not any("Run overdue chats now" in b.label for b in at.button)
    at = manager(str(VIEWS / "teams.py")).run()
    labels = _chat_titles(at)
    assert len(labels) == 4
    injected = next(x for x in labels if "Payroll check" in x)
    assert "\\</task\\>" in injected  # plan text escaped: shown, never rendered as markup
    assert any("OVERDUE TASK" in t.value for t in at.text)
    assert any(b.label == "Run overdue chats now" for b in at.button)
    assert [d for d in at.dataframe if "Left out" in d.value.columns]  # agent decisions under Interpretation


def _chat_titles(at) -> list[str]:
    """Each chat's bold heading line (date · topic) inside the Notification expander."""
    return [m.value for m in at.markdown if m.value.startswith("**20") and " · " in m.value]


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
