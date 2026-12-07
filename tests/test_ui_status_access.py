"""Phase 10: the Status page is for the Cutover Manager only, enforced in the page code.

Hiding it from the menu (ui/nav.py) is cosmetic; these tests open the page file directly,
which is what a typed URL or a stale session amounts to, and check every role.
"""

from pathlib import Path

import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

from chat_helpers import T1, T2, T3, build
from cutover.config import get_settings
from cutover.engine.access import Role
from cutover.ui.nav import PAGES, pages_for
from ui_helpers import as_viewer

UI = Path(__file__).resolve().parents[1] / "src" / "cutover" / "ui"
STATUS = str(UI / "views" / "status.py")
APP = str(UI / "app.py")

DENIED = [
    ("Assignee", {"email": T1}),
    ("Workstream Lead", {"stream": "Finance"}),
    ("Leadership", {}),
]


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


def _open(role: str, *, unlocked: bool = False, **who) -> AppTest:
    return as_viewer(AppTest.from_file(STATUS, default_timeout=30), role, unlocked=unlocked, **who).run()


@pytest.mark.parametrize(("role", "who"), DENIED)
@pytest.mark.parametrize("unlocked", [False, True])  # even a valid admin token does not open it
def test_status_page_denies_every_other_role(ui, role, who, unlocked):
    at = _open(role, unlocked=unlocked, **who)
    assert not at.exception
    assert any("Access denied" in e.value and "Cutover Manager" in e.value for e in at.error)
    assert not at.main.subheader  # (the sidebar has the viewer picker)
    assert not at.metric and not at.dataframe and not at.expander
    assert not at.main.button  # no Refresh, no Send now
    assert not any("heartbeat" in x.value.lower() for x in (*at.warning, *at.success))


def test_status_page_denies_cutover_manager_without_password(ui):
    """Phase 10b: choosing the role is not enough; without the admin password there is no viewer."""
    at = _open("Cutover Manager")
    assert not at.exception
    assert any("Access denied" in e.value for e in at.error)
    assert not at.main.subheader and not at.metric and not at.expander
    assert any("admin password" in i.value for i in at.sidebar.info)


def test_status_page_opens_for_the_cutover_manager(ui):
    at = _open("Cutover Manager", unlocked=True)
    assert not at.exception
    assert not any("Access denied" in e.value for e in at.error)
    heads = [h.value for h in at.subheader]
    assert "Agent heartbeat" in heads and "Configuration (secrets masked)" in heads
    assert any("No heartbeat yet" in w.value for w in at.warning)  # headline visible, nothing ran yet
    labels = " ".join(e.label for e in at.expander)
    for title in ("Heartbeat details", "Agent instance and clock", "Dashboard email (FR-13)",
                  "Effective configuration"):
        assert title in labels
    assert any(b.label == "Send dashboard email now" for b in at.button)


def test_navigation_lists_status_only_for_the_cutover_manager():
    assert "Status" in {p.title for p in pages_for("Cutover Manager")}
    for role in ("Assignee", "Workstream Lead", "Leadership", None, "", "Root"):  # unknown -> Assignee
        titles = {p.title for p in pages_for(role)}
        assert "Status" not in titles, role
        assert {"Dashboard", "Chat", "Readiness"} <= titles
    status = next(p for p in PAGES if p.title == "Status")
    assert status.roles == frozenset({Role.CUTOVER_MANAGER})
    assert sum(p.default for p in PAGES) == 1


@pytest.mark.parametrize(("role", "who"), [*DENIED, ("Cutover Manager", {})])
def test_router_runs_for_every_role(ui, role, who):
    at = as_viewer(AppTest.from_file(APP, default_timeout=30), role, unlocked=role == "Cutover Manager",
                   **who).run()
    assert not at.exception
