"""Phase 10 layout: headline numbers visible, every other section a collapsed one-liner.

AppTest renders the content of a collapsed expander too, so the other UI tests can still
read the tables inside; here we check the structure itself.
"""

from pathlib import Path

import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

from chat_helpers import T1, T2, T3, build
from cutover.config import get_settings
from cutover.ui.layout import section_label
from ui_helpers import as_viewer, manager

VIEWS = Path(__file__).resolve().parents[1] / "src" / "cutover" / "ui" / "views"


@pytest.fixture
def ui(tmp_path, monkeypatch):
    engine, ro, _, _ = build(tmp_path)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'db.sqlite'}")
    monkeypatch.setenv("PLAN_PATH", str(tmp_path / "plan.xlsx"))  # written by build()
    monkeypatch.setenv("ALLOWLIST_EMAILS", f"{T1},{T2},{T3}")
    monkeypatch.setenv("CUTOVER_MANAGER_EMAIL", T2)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    get_settings.cache_clear()
    st.cache_resource.clear()
    yield engine
    engine.dispose()
    ro.dispose()
    get_settings.cache_clear()
    st.cache_resource.clear()


def _page(name: str, role: str = "Cutover Manager", **who) -> AppTest:
    if role == "Cutover Manager":
        at = manager(str(VIEWS / name)).run()
    else:
        at = as_viewer(AppTest.from_file(str(VIEWS / name), default_timeout=30), role, **who).run()
    assert not at.exception
    return at


def _titles(at: AppTest) -> list[str]:
    """'**Overdue** (3) · :gray[...]' -> 'Overdue'."""
    return [e.label.split("**")[1] for e in at.expander if e.label.startswith("**")]


# the documented exceptions (client demo, CLAUDE.md): Phase 18 and Phase 19
OPEN_BY_DEFAULT = {"Progress by stream", "Cutover readiness by category and stream"}


def _all_collapsed(at: AppTest) -> None:
    assert at.expander, "page has no sections"
    opened = [e.label for e in at.expander if e.proto.expanded and e.label.split("**")[1] not in OPEN_BY_DEFAULT]
    assert not opened, opened


def test_section_label_shape():
    assert section_label("Overdue", "Tasks past their planned end", 3) == \
        "**Overdue** (3) · :gray[Tasks past their planned end]"
    assert section_label("Method", "How it works") == "**Method** · :gray[How it works]"


def test_dashboard_tiles_and_headline_visible_details_collapsed(ui):
    at = _page("dashboard.py", "Leadership")
    _all_collapsed(at)
    # Phase 18: "Progress by stream" (open, under the header) replaced "Progress by phase and stream"
    # Phase 19: "Cutover readiness by category and stream" (open) comes first, then "Progress by stream" (open)
    assert _titles(at) == ["Cutover readiness by category and stream", "Progress by stream", "Critical path",
                           "Cannot forecast", "Forecast method and assumptions",
                           "Completed tasks over time", "Overdue", "Blocked",
                           "Follow-up ladder", "Escalation contact warnings", "Dashboard email (FR-13)"]
    assert [e.proto.expanded for e in at.expander if e.label.startswith("**Progress by stream**")] == [True]
    assert [e.proto.expanded for e in at.expander
            if e.label.startswith("**Cutover readiness by category and stream**")] == [True]
    # Phase 14: one Blocked section (Blocked + On Hold - Manager + quarantined), no separate On hold
    # Phase 16: the header (progress ring, six-category legend, attention cards, forecast card with the
    # slip badge folded in) is visible, outside every section
    header = {"**Progress %**", "**5 tasks by status**", "⏰ **Overdue**", "⚠ **Critical overdue**", "✖ **Blocked**",
              "**Schedule forecast (FR-11)**"}
    shown = {m.value for m in at.markdown}
    inside = {m.value for e in at.expander for m in e.markdown}
    assert header <= shown and not header & inside
    legend = [v for v in shown if v.startswith("<span class=\"cut-swatch")]
    assert len(legend) == 6 and not set(legend) & inside
    # charts keep their table view, as tabs inside the section (no expander in an expander)
    assert {"Chart", "Table"} <= {t.label for t in at.tabs}


@pytest.mark.parametrize(("role", "who"), [("Assignee", {"email": T1}), ("Workstream Lead", {"stream": "Finance"})])
def test_dashboard_coordinator_sections_hidden_for_others(ui, role, who):
    titles = _titles(_page("dashboard.py", role, **who))
    assert "Dashboard email (FR-13)" not in titles and "Escalation contact warnings" not in titles
    assert "Progress by stream" not in titles  # Phase 18: Cutover Manager and Leadership only
    assert "Overdue" in titles


def test_plan_page_sections(ui):
    at = _page("plan.py")
    _all_collapsed(at)
    titles = _titles(at)
    for title in ("Errors", "Quarantined tasks", "Additional teams for merged rows", "Warnings by type", "Tasks",
                  "Task dependencies", "People and support teams", "Import history", "Audit events"):
        assert title in titles, title
    assert "Latest import" in [h.value for h in at.subheader]


def test_readiness_page_sections(ui):
    at = _page("readiness.py")
    _all_collapsed(at)
    # Phase 14: the category tabs show their table directly (with a one-line description); the follow-up
    # ladder lives in the Overdue tab; a "Status values" legend explains each status
    assert _titles(at) == ["Time travel", "Global pause", "Status override", "Follow-ups", "Status values"]
    assert [t.label for t in at.tabs] == ["Ready - Notified", "Waiting", "Blocked", "Unassigned ready",
                                          "Held by pause", "Completed", "Overdue", "Summary tasks"]
    # header tiles stay visible
    inside = {m.label for e in at.expander for m in e.metric}
    assert {"Simulated now", "Global pause", "Ready - Notified", "Waiting", "Blocked", "Unassigned ready",
            "Held by pause", "Completed", "Overdue"} <= {m.label for m in at.metric}
    assert "Ready" not in {m.label for m in at.metric}
    assert not {"Simulated now", "Global pause"} & inside


def test_readiness_controls_hidden_without_unlock_still_sections_for_tabs(ui):
    at = _page("readiness.py", "Leadership")
    titles = _titles(at)
    assert "Time travel" not in titles and "Status override" not in titles  # write controls: unlocked CM only
    assert "Follow-ups" in titles and "Status values" in titles
    assert "Summary tasks" in [t.label for t in at.tabs]  # Leadership sees Auto summary tasks too
