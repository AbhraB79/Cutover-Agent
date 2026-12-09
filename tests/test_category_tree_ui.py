"""Phase 19 Part B: "Cutover readiness by category and stream" on the Dashboard (read-only UI).

Native <details>/<summary> tree inside ONE Phase 10 section (no expander inside an expander), the shared filter
bar driving both sections, Expand all / Collapse all, Cutover Manager + Leadership only.
"""

from __future__ import annotations

import re
from zoneinfo import ZoneInfo

import pytest

from chat_helpers import NOW, T1
from cutover.engine import stream_progress as sp
from cutover.engine.categories import LABEL, Category
from cutover.ui import category_tree as ct
from cutover.ui import dash_filters as df
from test_stream_progress import base, crafted, mk, rows, ui  # noqa: F401 - shared fixtures
from test_ui_sections import _page, _titles

IST = ZoneInfo("Asia/Kolkata")
TITLE = ct.TITLE


def _tree_html(at) -> str:  # noqa: ANN001
    [body] = [e.proto.body for e in at.get("html") if 'class="cut-tree ' in e.proto.body]
    return body


def _table_html(at) -> str:  # noqa: ANN001
    [body] = [e.proto.body for e in at.get("html") if '<table class="cut-sp">' in e.proto.body]
    return body


# --- pure HTML -------------------------------------------------------------------------------------------------


def test_both_distribution_modes_have_the_right_columns(crafted):  # noqa: F811
    tree = sp.category_tree(crafted, NOW, 120)
    exec_html = ct.tree_html(tree, sp.TASK_EXECUTION, IST)
    nb = " "
    for label in ("Complete", f"Not{nb}started{nb}/ In{nb}progress", f"On{nb}Hold", "Total", "Pending",
                  f"Due{nb}next 2{nb}h", "Distribution"):
        assert f"<span>{label}</span>" in exec_html, label
    assert "% reviewed" not in exec_html and "Not reviewed</span>" not in exec_html
    review_html = ct.tree_html(tree, sp.REVIEW_STATUS, IST)
    for label in ("Reviewed", f"Not{nb}reviewed", "Total", f"%{nb}reviewed"):
        assert f"<span>{label}</span>" in review_html, label
    assert "Pending</span>" not in review_html and "Complete</span>" not in review_html
    assert 'class="cut-tree cut-tree-review"' in review_html and 'class="cut-tree cut-tree-exec"' in exec_html


def test_category_stream_and_total_rows(crafted):  # noqa: F811
    tree = sp.category_tree(crafted, NOW, 120)
    html = ct.tree_html(tree, sp.TASK_EXECUTION, IST)
    assert html.count('<details class="cut-tree-cat"') == len(tree.categories) == 3
    assert html.count('<details class="cut-tree-stream"') == sum(len(c.streams) for c in tree.categories) == 7
    assert html.count('class="cut-tree-row cut-tree-total"') == 1
    for name in ("Close", "Data", "(No category)", "Finance", "basis", "(No stream)"):
        assert f'<span class="cut-tree-name">{name}</span>' in html, name
    assert html.index(">(No category)<") > html.index(">Data<")  # blank category last


def test_expand_all_and_collapse_all_set_open_on_every_level(crafted):  # noqa: F811
    tree = sp.category_tree(crafted, NOW, 120)
    closed = ct.tree_html(tree, sp.TASK_EXECUTION, IST)
    opened = ct.tree_html(tree, sp.TASK_EXECUTION, IST, open_all=True)
    assert " open>" not in closed  # initial state / Collapse all: categories shown, children collapsed
    assert opened.count('<details class="cut-tree-cat" open>') == 3
    assert opened.count('<details class="cut-tree-stream" open>') == 7


def test_task_rows_natural_order_labels_reviewed_and_planned_end(base):  # noqa: F811
    from datetime import timedelta

    tasks = [mk(base, "TS-LEG-010", "Finance", Category.BLOCKED, reviewed=True, end=NOW + timedelta(hours=2)),
             mk(base, "TS-LEG-002", "Finance", Category.COMPLETED),
             mk(base, "TS-LEG-1", "Finance", Category.WAITING)]
    html = ct.tasks_html(tuple(tasks), IST)
    ids = re.findall(r'<td class="cut-tree-tid">([^<]+)</td>', html)
    assert ids == ["TS-LEG-1", "TS-LEG-002", "TS-LEG-010"]  # natural order, not text order
    assert f"{LABEL[Category.BLOCKED]}</td>" in html and f"{LABEL[Category.COMPLETED]}</td>" in html
    assert "<td>Yes</td>" in html and html.count("<td>No</td>") == 2
    assert (NOW + timedelta(hours=2)).astimezone(IST).strftime("%Y-%m-%d %H:%M") in html
    assert html.count(">no planned end<") == 2
    for header in ("Task ID", "Task", "Assignee", "Status", "Reviewed", "Planned end"):
        assert f"<th>{header}</th>" in html


def test_plan_text_is_escaped(base):  # noqa: F811
    evil = "<img src=x onerror=alert(1)>"
    tree = sp.category_tree([replace_name(mk(base, "X", evil, cat=evil), evil)], NOW, 120)
    html = ct.tree_html(tree, sp.TASK_EXECUTION, IST, open_all=True)
    assert "<img" not in html and "&lt;img src=x onerror=alert(1)&gt;" in html


def replace_name(row, name):  # noqa: ANN001, ANN201
    from dataclasses import replace

    return replace(row, name=name, owner=name)


def test_phase_pill_options_and_mapping(crafted):  # noqa: F811
    assert df.phase_options(crafted) == ["All phases", "Go-Live", "Pre", "(none)"]
    assert df.phase_filter("All phases") is None and df.phase_filter(None) is None
    assert df.phase_filter("(none)") == sp.BLANK_PHASE and df.phase_filter("Pre") == "Pre"


# --- the page ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("role", "who", "sees"), [
    ("Leadership", {}, True), ("Cutover Manager", {}, True),
    ("Assignee", {"email": T1}, False), ("Workstream Lead", {"stream": "Finance"}, False)])
def test_role_visibility_and_open_by_default(ui, role, who, sees):  # noqa: ANN001
    at = _page("dashboard.py", role, **who)
    titles = _titles(at)
    assert (TITLE in titles) is sees
    assert bool([e for e in at.get("html") if 'class="cut-tree ' in e.proto.body]) is sees
    if sees:
        assert titles.index(TITLE) + 1 == titles.index("Progress by stream")  # directly before
        assert [e.proto.expanded for e in at.expander if e.label.startswith(f"**{TITLE}**")] == [True]
        assert {g.proto.label for g in at.get("button_group")} == {"Phase", "Distribution"}  # rendered once
        assert len(at.get("button_group")) == 2
    else:
        assert not at.get("button_group")


def _expanders_inside(node) -> int:  # noqa: ANN001
    n = 0
    for child in getattr(node, "children", {}).values():
        n += (child.type == "expander") + _expanders_inside(child)
    return n


def test_no_expander_inside_an_expander(ui):  # noqa: ANN001
    at = _page("dashboard.py", "Leadership")
    assert at.expander
    assert _expanders_inside(at._tree) == len(at.expander)  # the walker sees every expander on the page
    for e in at.expander:
        assert _expanders_inside(e) == 0, e.label
    assert "<details" in _tree_html(at)  # the tree nests native details, not Streamlit expanders


def test_expand_all_and_collapse_all_buttons(ui):  # noqa: ANN001
    at = _page("dashboard.py", "Leadership")
    assert " open>" not in _tree_html(at)  # initial: children collapsed
    next(b for b in at.button if b.label == "Expand all").click().run()
    assert not at.exception
    html = _tree_html(at)
    assert html.count('<details class="cut-tree-cat" open>') == html.count('<details class="cut-tree-cat"')
    assert html.count('<details class="cut-tree-stream" open>') == html.count('<details class="cut-tree-stream"')
    at.run()  # stays open across a rerun (session_state)
    assert '<details class="cut-tree-cat" open>' in _tree_html(at)
    next(b for b in at.button if b.label == "Collapse all").click().run()
    assert " open>" not in _tree_html(at)


def test_shared_selection_drives_both_sections(ui):  # noqa: ANN001
    at = _page("dashboard.py", "Leadership")
    assert ">HR</span>" in _tree_html(at) and ">HR</td>" in _table_html(at)
    at.button_group(key=df.PHASE_KEY).set_value("Tech Cutover").run()  # task A only (Basis)
    assert not at.exception
    tree, table = _tree_html(at), _table_html(at)
    assert ">Basis</span>" in tree and ">HR</span>" not in tree
    assert ">Basis</td>" in table and ">HR</td>" not in table
    at.button_group(key=df.DIST_KEY).set_value(sp.REVIEW_STATUS).run()
    tree, table = _tree_html(at), _table_html(at)
    assert "cut-tree-review" in tree and "Not reviewed: 1 of 1" in table and "Not reviewed: 1 of 1" in tree
    for old in ("sp_phase", "sp_dist"):  # Progress by stream no longer has its own Phase / Distribution widgets
        with pytest.raises(KeyError):
            at.button_group(key=old)


def test_tree_grand_total_matches_the_header_total(ui):  # noqa: ANN001
    at = _page("dashboard.py", "Leadership")
    total = re.search(r'cut-tree-total">.*?cut-tc-total"><span class="cut-sp-badge">(\d+)<', _tree_html(at))
    assert total and total.group(1) == "5"  # the five fixture tasks, as in "5 tasks by status"
