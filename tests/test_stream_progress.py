"""Phase 18 Part 2: Dashboard "Progress by stream" (read-only, shared classifier, CM + Leadership only)."""

from __future__ import annotations

import csv
import io
import itertools
import json
from collections import Counter
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from chat_helpers import NOW, T1, T2, settings
from cutover.engine import queries
from cutover.engine import stream_progress as sp
from cutover.engine.access import AccessError, Principal, Role
from cutover.engine.categories import LABEL, Category
from cutover.engine.queries import snapshot, work_rows
from cutover.db import Event
from cutover.ui import charts
from cutover.ui import stream_progress as ui_sp
from plan_helpers import FixedClock
from test_ui_sections import _page, _titles, ui  # noqa: F401 - shared page fixture

VIEWS = Path(__file__).resolve().parents[1] / "src" / "cutover" / "ui" / "views"
LEAD, CM = Principal(Role.LEADERSHIP), Principal(Role.CUTOVER_MANAGER, T2)


@pytest.fixture
def rows(ui):  # noqa: ANN001
    with Session(ui) as s:
        return snapshot(s, LEAD, NOW, settings()).rows


@pytest.fixture
def base(rows):  # noqa: ANN001
    return rows[0]


def mk(base, tid, stream="Finance", group=Category.WAITING, *,  # noqa: ANN001
       phase="Go-Live", cat=None, reviewed=False, end=None, auto=False):
    return replace(base, task_id=tid, stream=stream, group=group, phase=phase, plan_category=cat, reviewed=reviewed,
                   planned_end=end, auto_summary=auto)


@pytest.fixture
def crafted(base):  # noqa: ANN001
    """10 tasks over 3 streams (one blank), 2 phases (one blank), 2 categories (some blank)."""
    return [
        mk(base, "F1", "Finance", Category.COMPLETED, cat="Close", reviewed=True),
        mk(base, "F2", "Finance", Category.READY_NOTIFIED, cat="Close", reviewed=True),
        mk(base, "F3", "Finance", Category.BLOCKED, phase="Pre", cat="Data"),
        mk(base, "F4", "Finance", Category.WAITING, phase=None),
        mk(base, "B1", "basis", Category.COMPLETED, phase="Pre", cat="Data", reviewed=True),
        mk(base, "B2", "basis", Category.HELD, cat="Data"),
        mk(base, "B3", "basis", Category.UNASSIGNED, phase="Pre"),
        mk(base, "N1", None, Category.COMPLETED, phase="Pre", cat="Close"),
        mk(base, "N2", "  ", Category.COMPLETED, phase=None, cat="  "),
        mk(base, "S1", "Finance", Category.COMPLETED, auto=True, reviewed=True),  # Auto summary: never counted
    ]


def by_name(table: sp.StreamTable) -> dict[str, sp.StreamRow]:
    return {r.stream: r for r in table.rows}


# --- counts from the shared classifier ---------------------------------------------------------------------


def test_counts_per_stream_equal_the_classifier(rows):
    table = sp.build(rows, NOW, 120)
    expected: dict[str, Counter] = {}
    for r in work_rows(rows):
        expected.setdefault((r.stream or "").strip() or sp.NO_STREAM, Counter())[r.group] += 1
    got = by_name(table)
    assert set(got) == set(expected)
    for stream, c in expected.items():
        row = got[stream]
        assert row.complete == c[Category.COMPLETED]
        assert row.on_hold == c[Category.BLOCKED]
        assert row.not_started == (c[Category.WAITING] + c[Category.READY_NOTIFIED] + c[Category.UNASSIGNED]
                                   + c[Category.HELD])
        assert row.total == sum(c.values())


def test_crafted_table_rows_order_auto_summary_and_totals(crafted):
    table = sp.build(crafted, NOW, 120)
    assert [r.stream for r in table.rows] == ["basis", "Finance", sp.NO_STREAM]  # by name, (No stream) last
    f, b, n = by_name(table)["Finance"], by_name(table)["basis"], by_name(table)[sp.NO_STREAM]
    assert (f.complete, f.not_started, f.on_hold, f.total, f.pending, f.reviewed) == (1, 2, 1, 4, 3, 2)
    assert (b.complete, b.not_started, b.on_hold, b.total, b.pending, b.reviewed) == (1, 2, 0, 3, 2, 1)
    assert (n.complete, n.total, n.pending) == (2, 2, 0)  # None and blank stream together
    assert table.total.total == 9  # S1 (Auto summary) left out
    assert f.reviewed_pct == 50.0


@pytest.mark.parametrize(("phase", "category", "pending_only"),
                         list(itertools.product([None, "Go-Live", "Pre"], [None, "Close", "Data"], [False, True])))
def test_every_filter_combination_keeps_the_invariants(crafted, phase, category, pending_only):
    table = sp.build(crafted, NOW, 120, sp.Filters(phase, category, pending_only))
    kept = [r for r in crafted if not r.auto_summary
            and (phase is None or r.phase == phase) and (category is None or r.plan_category == category)
            and (not pending_only or r.group != Category.COMPLETED)]
    assert table.total.total == len(kept)
    for field in ("complete", "not_started", "on_hold", "reviewed", "due_soon"):
        assert getattr(table.total, field) == sum(getattr(r, field) for r in table.rows), field
    for r in (*table.rows, table.total):
        assert r.pending == r.total - r.complete and r.total == r.complete + r.not_started + r.on_hold
    assert all(r.total > 0 for r in table.rows)  # no empty stream rows (the total row may be 0: nothing matched)
    if pending_only:
        assert table.total.complete == 0 and all(r.pending > 0 for r in table.rows)
    assert table.filters.as_dict() == {"phase": phase or "All", "category": category or "All",
                                       "pending_only": pending_only}


def test_phase_and_category_filters_by_hand(crafted):
    pre = by_name(sp.build(crafted, NOW, 120, sp.Filters(phase="Pre")))
    assert {k: v.total for k, v in pre.items()} == {"Finance": 1, "basis": 2, sp.NO_STREAM: 1}
    data = by_name(sp.build(crafted, NOW, 120, sp.Filters(category="Data")))
    assert {k: (v.total, v.on_hold) for k, v in data.items()} == {"Finance": (1, 1), "basis": (2, 0)}
    both = sp.build(crafted, NOW, 120, sp.Filters(phase="Pre", category="Data", pending_only=True))
    assert [(r.stream, r.total) for r in both.rows] == [("Finance", 1)]


def test_pending_only_hides_streams_with_nothing_pending(crafted):
    table = sp.build(crafted, NOW, 120, sp.Filters(pending_only=True))
    assert sp.NO_STREAM not in by_name(table)  # its two tasks are Completed
    assert by_name(table)["Finance"].total == 3


def test_blank_phase_and_category_only_under_all_and_options_skip_blanks(crafted):
    phases, cats = sp.options(crafted)
    assert phases == ("Go-Live", "Pre") and cats == ("Close", "Data")
    assert sp.build(crafted, NOW, 120).total.total == 9
    named = sum(sp.build(crafted, NOW, 120, sp.Filters(phase=p)).total.total for p in phases)
    assert named == 9 - 2  # F4 and N2 have no phase


def test_filters_hidden_when_no_value(base):
    rows = [mk(base, "X", phase=None, cat=None), mk(base, "Y", phase="  ", cat="")]
    assert sp.options(rows) == ((), ())


# --- Due next 2 h ----------------------------------------------------------------------------------------


def test_due_next_window_edges_completed_overdue_and_no_planned_end(base):
    m = timedelta(minutes=1)
    rows = [mk(base, "now", end=NOW), mk(base, "edge", end=NOW + 120 * m), mk(base, "in", end=NOW + 30 * m),
            mk(base, "after", end=NOW + 121 * m), mk(base, "overdue", end=NOW - m),
            mk(base, "done", group=Category.COMPLETED, end=NOW + 30 * m),
            mk(base, "none1"), mk(base, "none2", group=Category.BLOCKED),
            mk(base, "none-done", group=Category.COMPLETED)]
    table = sp.build(rows, NOW, 120)
    assert table.total.due_soon == 3  # now, edge, in
    assert table.no_planned_end == 2  # open tasks only; a Completed one is not "due"
    assert ui_sp.footnote(table) == "2 tasks have no planned end and are not counted in 'Due next 2 h'."
    assert sp.build(rows, NOW, 30).total.due_soon == 2 and sp.due_label(90) == "Due next 90 min"
    every_end = [mk(base, "a", end=NOW)]
    assert ui_sp.footnote(sp.build(every_end, NOW, 120)) is None


def test_due_next_uses_the_derived_planned_end_from_the_forecast(rows):
    """The fixture plan has dated tasks; TaskRow.planned_end is THE planned end (plan or forecast-derived)."""
    assert all(r.planned_end is not None for r in work_rows(rows))
    end = min(r.planned_end for r in work_rows(rows) if r.group != Category.COMPLETED)
    table = sp.build(rows, end - timedelta(minutes=10), 120)
    assert table.total.due_soon >= 1 and table.no_planned_end == 0


def test_due_soon_minutes_setting_default_and_bounds(monkeypatch):
    from cutover.config import Settings

    assert Settings(database_url="sqlite://").due_soon_minutes == 120
    monkeypatch.setenv("DUE_SOON_MINUTES", "45")
    assert Settings(database_url="sqlite://").due_soon_minutes == 45
    with pytest.raises(ValueError):
        Settings(database_url="sqlite://", due_soon_minutes=0)


# --- wording, HTML, distribution modes --------------------------------------------------------------


def test_wording_matches_the_readiness_categories():
    for c in (Category.WAITING, Category.READY_NOTIFIED, Category.UNASSIGNED, Category.HELD):
        assert LABEL[c] in sp.HELP[sp.NOT_STARTED_LABEL]
    assert "In Progress" in sp.HELP[sp.NOT_STARTED_LABEL]
    assert LABEL[Category.BLOCKED] in sp.HELP[sp.ON_HOLD_LABEL] and "On Hold - Manager" in sp.HELP[sp.ON_HOLD_LABEL]
    assert LABEL[Category.COMPLETED] in sp.HELP[sp.COMPLETE_LABEL]
    assert sp.NOT_STARTED_LABEL == "Not started / In progress"
    assert "plan's Category column" in ui_sp.CATEGORY_HELP


def test_table_html_escapes_plan_text_and_has_every_column(base):
    rows = [mk(base, "X", "<script>alert(1)</script>"), mk(base, "Y", "R&D", Category.COMPLETED, reviewed=True)]
    html = ui_sp.table_html(sp.build(rows, NOW, 120), sp.TASK_EXECUTION)
    assert "<script>" not in html and "&lt;script&gt;" in html and "R&amp;D" in html
    for h, _ in ui_sp.headers(120):
        assert f"><span>{ui_sp.header_text(h)}</span></th>" in html.replace("&#x27;", "'"), h  # display text
    assert 'class="cut-sp-total"' in html and ">Total</td>" in html
    review = ui_sp.table_html(sp.build(rows, NOW, 120), sp.REVIEW_STATUS)
    assert "Reviewed: 1 of 1" in review and "Not reviewed: 1 of 1" in review and "On Hold:" not in review


# --- export --------------------------------------------------------------------------------------------


def _csv(data: bytes) -> list[list[str]]:
    assert data.startswith(b"\xef\xbb\xbf")  # UTF-8 BOM: Excel reads it
    return list(csv.reader(io.StringIO(data.decode("utf-8-sig"))))


def test_csv_is_the_filtered_table(crafted):
    table = sp.build(crafted, NOW, 120, sp.Filters(phase="Pre"))
    lines = _csv(sp.export_csv(LEAD, table))
    assert lines[0] == ["Stream", "Reviewed", "Reviewed %", "Complete", "Not started / In progress", "On Hold",
                        "Total", "Pending", "Due next 2 h"]
    assert [ln[0] for ln in lines[1:]] == [*(r.stream for r in table.rows), "Total"]
    assert lines[-1][6] == str(table.total.total)


@pytest.mark.parametrize("name", ["=HYPERLINK(\"http://x\")", "+1+1", "-2", "@SUM(A1)"])
def test_csv_formula_injection_is_neutralised(base, name):
    lines = _csv(sp.export_csv(CM, sp.build([mk(base, "X", name)], NOW, 120)))
    assert lines[1][0] == "'" + name
    assert lines[1][6] == "1"  # numbers stay numbers


def test_safe_cell_rules():
    for bad in ("=1", "+1", "-1", "@x", "\tx", "\rx"):  # tab / CR too (stream names are trimmed before this)
        assert sp.safe_cell(bad) == "'" + bad
    assert sp.safe_cell(5) == 5 and sp.safe_cell("Finance") == "Finance" and sp.safe_cell("a=b") == "a=b"


@pytest.mark.parametrize("role", [Role.ASSIGNEE, Role.WORKSTREAM_LEAD])
def test_export_and_audit_refuse_other_roles(ui, crafted, role):  # noqa: ANN001
    who = Principal(role, T1) if role == Role.ASSIGNEE else Principal(role, stream="Finance")
    table = sp.build(crafted, NOW, 120)
    with pytest.raises(AccessError):
        sp.export_csv(who, table)
    with pytest.raises(AccessError):
        sp.record_export(ui, who, table, FixedClock(NOW), actor="ui:x")
    with Session(ui) as s:
        assert not s.scalars(select(Event).where(Event.event_type == sp.EXPORT_EVENT)).all()


def test_export_writes_one_audit_event_without_cell_contents(ui, crafted):  # noqa: ANN001
    table = sp.build(crafted, NOW, 120, sp.Filters(category="Data", pending_only=True))
    sp.record_export(ui, LEAD, table, FixedClock(NOW), actor="ui:Leadership")
    with Session(ui) as s:
        [ev] = s.scalars(select(Event).where(Event.event_type == sp.EXPORT_EVENT)).all()
    after = json.loads(ev.after_json)
    assert ev.actor == "ui:Leadership" and ev.entity_id == "progress_by_stream"
    assert after == {"viewer_role": "Leadership", "rows": len(table.rows),
                     "filters": {"phase": "All", "category": "Data", "pending_only": True}}
    assert "Finance" not in ev.after_json and "basis" not in ev.after_json


# --- the page: role visibility, open by default, old chart gone ---------------------------------------------


@pytest.mark.parametrize(("role", "who", "sees"), [
    ("Leadership", {}, True), ("Cutover Manager", {}, True),
    ("Assignee", {"email": T1}, False), ("Workstream Lead", {"stream": "Finance"}, False)])
def test_section_visible_for_cutover_manager_and_leadership_only(ui, role, who, sees):  # noqa: ANN001
    at = _page("dashboard.py", role, **who)
    assert ("Progress by stream" in _titles(at)) is sees
    tables = [e.proto.body for e in at.get("html") if '<table class="cut-sp">' in e.proto.body]
    assert bool(tables) is sees
    if sees:
        assert [e.proto.expanded for e in at.expander if e.label.startswith("**Progress by stream**")] == [True]
        assert [b.proto.label for b in at.get("download_button")] == ["Export CSV"]
        assert [t.proto.label for t in at.get("toggle")] == ["Pending only"]
        assert [g.proto.label for g in at.get("button_group")] == ["Phase", "Distribution"]  # no Category data
    else:
        assert not at.get("download_button") and not at.get("button_group")


def test_old_chart_is_gone_and_its_shared_helpers_remain(ui):  # noqa: ANN001
    at = _page("dashboard.py", "Leadership")
    assert "Progress by phase and stream" not in _titles(at)
    source = (VIEWS / "dashboard.py").read_text()
    assert "status_by" not in source and "progress_by" not in source
    assert not hasattr(charts, "status_by") and not hasattr(charts, "legend_name")
    assert callable(queries.progress_by) and queries.GROUPS and queries.GROUP_LABEL  # chat still uses them
    assert all(not e.proto.body.count("Progress by phase") for e in at.get("html"))


def _stream_table(at) -> str:  # noqa: ANN001
    [body] = [e.proto.body for e in at.get("html") if '<table class="cut-sp">' in e.proto.body]  # not the tree
    return body


def test_page_filters_change_the_table(ui):  # noqa: ANN001
    at = _page("dashboard.py", "Leadership")
    full = _stream_table(at)
    assert ">Finance</td>" in full and ">HR</td>" in full and ">Basis</td>" in full
    # Phase 19: Phase and Distribution come from the shared filter bar (ui/dash_filters.py)
    at.button_group(key="dash_phase").set_value("Tech Cutover").run()  # task A only (Basis)
    assert not at.exception
    phase = _stream_table(at)
    assert ">Basis</td>" in phase and ">Finance</td>" not in phase
    at.button_group(key="dash_dist").set_value(sp.REVIEW_STATUS).run()
    assert "Not reviewed: 1 of 1" in _stream_table(at)
    at.button_group(key="dash_phase").set_value("All phases").run()
    at.toggle(key="sp_pending").set_value(True).run()
    assert not at.exception and ">Finance</td>" in _stream_table(at)  # nothing is Completed in the fixture



# --- restyle: badges, one Reviewed pill, dashes for zero, coloured headers ---------------------------------


def test_reviewed_count_and_percentage_are_one_pill():
    row = sp.StreamRow("Finance", complete=2, not_started=5, on_hold=1, reviewed=6)  # 6 of 8 = 75%
    pill = ui_sp.reviewed_pill(row)
    assert pill == ('<span class="cut-sp-badge cut-sp-rev">6<span class="cut-sp-dot"> \u00b7 </span>'
                    '<span class="cut-sp-pct">75%</span></span>')
    assert pill.count('class="cut-sp-badge') == 1  # one pill, not two numbers side by side
    cells = ui_sp._cells(row, sp.TASK_EXECUTION)
    assert f'<td class="cut-sp-c-reviewed">{pill}</td>' in cells


def test_zeros_render_as_a_muted_dash_and_numbers_as_badges():
    assert ui_sp.badge(0) == '<span class="cut-sp-zero" aria-label="0">\u2013</span>'
    assert ui_sp.badge(7) == '<span class="cut-sp-badge">7</span>'
    row = sp.StreamRow("HR", not_started=3)  # complete, on hold, reviewed, due: 0
    cells = ui_sp._cells(row, sp.TASK_EXECUTION)
    for key in ("reviewed", "complete", "on_hold", "due"):
        assert f'<td class="cut-sp-c-{key}"><span class="cut-sp-zero" aria-label="0">\u2013</span></td>' in cells
    assert '<td class="cut-sp-c-not_started"><span class="cut-sp-badge">3</span></td>' in cells
    assert ">0<" not in cells  # no zero badge anywhere


def test_headers_have_the_expected_labels_and_column_classes(base):
    html = ui_sp.table_html(sp.build([mk(base, "X")], NOW, 120), sp.TASK_EXECUTION)
    expected = [("stream", "Stream"), ("dist", "Distribution"), ("reviewed", "Reviewed"), ("complete", "Complete"),
                ("not_started", "Not started / In progress"), ("on_hold", "On Hold"), ("total", "Total"),
                ("pending", "Pending"), ("due", "Due next 2 h")]
    assert [k for k, _ in expected] == list(ui_sp.COLUMNS)
    for key, label in expected:
        assert f'<th class="cut-sp-c-{key}" title=' in html, key
        assert f"<span>{ui_sp.header_text(label)}</span></th>" in html, key
    assert html.count("<col ") == len(ui_sp.COLUMNS)  # fixed widths per column
    assert '<tr class="cut-sp-total">' in html



# --- header tabs: labels unchanged, non-breaking spaces only where they help --------------------------------


def test_header_labels_are_unchanged():
    assert [h for h, _ in ui_sp.headers(120)] == [
        "Stream", "Distribution", "Reviewed", "Complete", "Not started / In progress", "On Hold", "Total",
        "Pending", "Due next 2 h"]
    for h, _ in ui_sp.headers(120):  # the display text is the label with some spaces made non-breaking
        assert ui_sp.header_text(h).replace(ui_sp.NBSP, " ") == h


def test_non_breaking_spaces_wrap_headers_where_they_read_well(base):
    nb = ui_sp.NBSP
    assert ui_sp.header_text("Due next 2 h") == f"Due{nb}next 2{nb}h"  # wraps only as "Due next" / "2 h"
    assert ui_sp.header_text("Due next 90 min") == f"Due{nb}next 90{nb}min"
    assert ui_sp.header_text("On Hold") == f"On{nb}Hold"  # never splits
    assert ui_sp.header_text("Not started / In progress") == f"Not{nb}started{nb}/ In{nb}progress"  # after "/"
    assert ui_sp.header_text("Stream") == "Stream"
    html = ui_sp.table_html(sp.build([mk(base, "X")], NOW, 120), sp.TASK_EXECUTION)
    assert f"<span>Due{nb}next 2{nb}h</span>" in html and f"<span>On{nb}Hold</span>" in html
