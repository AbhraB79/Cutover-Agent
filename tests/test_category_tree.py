"""Phase 19 Part A: the Category -> Stream -> Task tree (engine, pure, read-only).

The tree reuses engine.stream_progress.build() per category, so its counts follow the Phase 14 classifier and
the Phase 18 mapping exactly. Auto summary tasks are excluded; the phase filter supports a blank phase.
"""

from __future__ import annotations

from collections import Counter

import pytest

from cutover.engine import stream_progress as sp
from cutover.engine.categories import Category
from cutover.engine.queries import kpis, work_rows
from chat_helpers import NOW
from test_stream_progress import base, crafted, mk, rows, ui  # noqa: F401 - shared fixtures

FIELDS = ("complete", "not_started", "on_hold", "reviewed", "due_soon")
_NOT_STARTED = {Category.WAITING, Category.READY_NOTIFIED, Category.UNASSIGNED, Category.HELD}


def _names(tree: sp.CategoryTree) -> dict[str, list[str]]:
    return {c.category: [s.row.stream for s in c.streams] for c in tree.categories}


def test_tree_levels_and_blank_category_and_stream(crafted):  # noqa: F811
    tree = sp.category_tree(crafted, NOW, 120)
    assert _names(tree) == {"Close": ["Finance", sp.NO_STREAM], "Data": ["basis", "Finance"],
                            sp.NO_CATEGORY: ["basis", "Finance", sp.NO_STREAM]}
    assert [c.category for c in tree.categories][-1] == sp.NO_CATEGORY  # blank category last
    tasks = {c.category: {s.row.stream: [t.task_id for t in s.tasks] for s in c.streams} for c in tree.categories}
    assert tasks[sp.NO_CATEGORY] == {"basis": ["B3"], "Finance": ["F4"], sp.NO_STREAM: ["N2"]}
    assert all(t.task_id != "S1" for c in tree.categories for s in c.streams for t in s.tasks)  # Auto summary
    assert tree.total.stream == sp.TOTAL and tree.total.total == 9


def test_category_totals_equal_the_sum_of_their_streams(crafted):  # noqa: F811
    tree = sp.category_tree(crafted, NOW, 120)
    for c in tree.categories:
        assert c.row.stream == c.category
        for f in FIELDS:
            assert getattr(c.row, f) == sum(getattr(s.row, f) for s in c.streams), (c.category, f)
        assert c.row.total == sum(s.row.total for s in c.streams)
    for f in FIELDS:
        assert getattr(tree.total, f) == sum(getattr(c.row, f) for c in tree.categories), f


def test_streams_equal_the_sum_of_their_tasks(crafted):  # noqa: F811
    tree = sp.category_tree(crafted, NOW, 120)
    for c in tree.categories:
        for s in c.streams:
            groups = Counter(t.group for t in s.tasks)
            assert s.row.total == len(s.tasks)
            assert s.row.complete == groups[Category.COMPLETED]
            assert s.row.on_hold == groups[Category.BLOCKED]
            assert s.row.not_started == sum(groups[g] for g in _NOT_STARTED)
            assert s.row.reviewed == sum(t.reviewed for t in s.tasks)
            assert s.row.pending == s.row.total - s.row.complete


def test_grand_total_equals_the_readiness_total(rows):  # noqa: F811
    """Readiness / Dashboard total (kpis) already leaves Auto summary tasks out; the tree matches it."""
    tree = sp.category_tree(rows, NOW, 120)
    assert tree.total.total == kpis(rows)["total"] == len(work_rows(rows))
    assert tree.total == sp.build(rows, NOW, 120).total  # same counts as Progress by stream (all filters off)


@pytest.mark.parametrize("phase", [None, "Go-Live", "Pre", sp.BLANK_PHASE])
def test_each_phase_and_the_blank_phase(crafted, phase):  # noqa: F811
    tree = sp.category_tree(crafted, NOW, 120, phase)
    ids = {t.task_id for c in tree.categories for s in c.streams for t in s.tasks}
    expected = {r.task_id for r in crafted if not r.auto_summary
                and (phase is None or ((r.phase or "").strip() == phase))}
    assert ids == expected and tree.total.total == len(expected)
    assert tree.total == sp.build(crafted, NOW, 120, sp.Filters(phase=phase)).total  # both sections agree


def test_phase_slices_add_up_to_all_phases(crafted):  # noqa: F811
    phases, _ = sp.options(crafted)
    assert sp.has_blank_phase(crafted)
    slices = [*phases, sp.BLANK_PHASE]
    assert sum(sp.category_tree(crafted, NOW, 120, p).total.total for p in slices) == \
        sp.category_tree(crafted, NOW, 120).total.total
    blank = sp.category_tree(crafted, NOW, 120, sp.BLANK_PHASE)
    assert sorted(t.task_id for c in blank.categories for s in c.streams for t in s.tasks) == ["F4", "N2"]


def test_blank_phase_marker_in_filters_and_audit(crafted):  # noqa: F811
    assert sp.Filters(phase=sp.BLANK_PHASE).as_dict()["phase"] == sp.NO_PHASE == "(none)"
    assert sp.Filters().as_dict()["phase"] == "All" and sp.Filters(phase="Pre").as_dict()["phase"] == "Pre"
    assert sp.build(crafted, NOW, 120, sp.Filters(phase=sp.BLANK_PHASE)).total.total == 2


def test_has_blank_phase_false_when_every_task_has_one(base):  # noqa: F811
    assert not sp.has_blank_phase([mk(base, "A", phase="Pre"), mk(base, "B", phase="Go-Live")])
    assert not sp.has_blank_phase([mk(base, "S", phase=None, auto=True), mk(base, "A", phase="Pre")])  # Auto summary


def test_due_and_no_planned_end_match_progress_by_stream(crafted):  # noqa: F811
    tree = sp.category_tree(crafted, NOW, 120)
    table = sp.build(crafted, NOW, 120)
    assert tree.no_planned_end == table.no_planned_end and tree.total.due_soon == table.total.due_soon


def test_empty_view_gives_an_empty_tree():
    tree = sp.category_tree([], NOW, 120)
    assert tree.categories == () and tree.total.total == 0


def test_distribution_label_wording():
    assert sp.DISTRIBUTIONS == ("Task execution status", "Review status")
