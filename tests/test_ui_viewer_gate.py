"""Phase 10b: choosing the viewer "Cutover Manager" needs the admin password (ui/guard.py).

Without it viewer_sidebar() returns no principal, so no page can treat the session as the
Cutover Manager, for reading (Status) or writing. Leadership stays selectable without one
(known PoC gap until real sign-in).
"""

from pathlib import Path

import pytest
import streamlit as st
from sqlalchemy import select
from sqlalchemy.orm import Session
from streamlit.testing.v1 import AppTest

from chat_helpers import T1, T2, T3, build
from cutover.config import get_settings
from cutover.db import Event
from cutover.ui.guard import SESSION_KEY, unlock_token
from ui_helpers import as_viewer

VIEWS = Path(__file__).resolve().parents[1] / "src" / "cutover" / "ui" / "views"
DASHBOARD = str(VIEWS / "dashboard.py")
STATUS = str(VIEWS / "status.py")


@pytest.fixture
def ui(tmp_path, monkeypatch):
    engine, ro, _, _ = build(tmp_path)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'db.sqlite'}")
    monkeypatch.setenv("ALLOWLIST_EMAILS", f"{T1},{T2},{T3}")
    monkeypatch.setenv("CUTOVER_MANAGER_EMAIL", T2)
    get_settings.cache_clear()
    st.cache_resource.clear()
    yield engine
    engine.dispose()
    ro.dispose()
    get_settings.cache_clear()
    st.cache_resource.clear()


def _pw_box(at: AppTest):
    return next(t for t in at.sidebar.text_input if "Admin password" in t.label)


def test_cutover_manager_view_needs_password_then_lock_ends_it(ui):
    at = as_viewer(AppTest.from_file(DASHBOARD, default_timeout=30), "Cutover Manager").run()
    assert not at.exception and not at.metric  # no viewer, no data
    assert any("admin password" in i.value for i in at.sidebar.info)

    _pw_box(at).input("wrong guess")
    at.sidebar.button[-1].click().run()
    assert any("Wrong password" in e.value for e in at.error) and not at.metric
    with Session(ui) as s:
        ev = s.scalars(select(Event).where(Event.event_type == "ui_unlock_failed")).one()
    assert ev.actor == "ui:Cutover Manager" and "wrong guess" not in (ev.reason or "")  # never the attempt

    _pw_box(at).input("test-admin-password")
    at.sidebar.button[-1].click().run()
    assert not at.exception and at.metric  # now the Cutover Manager dashboard
    assert SESSION_KEY in at.session_state and at.session_state[SESSION_KEY] != "test-admin-password"

    at.sidebar.button(key="ui_admin_lock").click().run()
    assert not at.metric and any("admin password" in i.value for i in at.sidebar.info)


def test_no_admin_password_configured_means_no_cutover_manager(ui, monkeypatch):
    monkeypatch.setenv("UI_ADMIN_PASSWORD", "")
    get_settings.cache_clear()
    at = as_viewer(AppTest.from_file(STATUS, default_timeout=30), "Cutover Manager").run()
    at.session_state[SESSION_KEY] = unlock_token("")  # even a forged token for the empty password
    at.run()
    assert not at.exception
    assert any("Access denied" in e.value for e in at.error)
    assert any("UI_ADMIN_PASSWORD is not set" in w.value for w in at.sidebar.warning)


def test_token_from_an_old_password_no_longer_unlocks(ui, monkeypatch):
    """After rotating UI_ADMIN_PASSWORD, sessions unlocked with the old one fall back to locked."""
    at = as_viewer(AppTest.from_file(STATUS, default_timeout=30), "Cutover Manager").run()
    at.session_state[SESSION_KEY] = unlock_token("old-password")
    at.run()
    assert any("Access denied" in e.value for e in at.error)


def test_leadership_needs_no_password(ui):
    at = as_viewer(AppTest.from_file(DASHBOARD, default_timeout=30), "Leadership").run()
    assert not at.exception and at.metric
    assert not any("Admin password" in t.label for t in at.sidebar.text_input)
