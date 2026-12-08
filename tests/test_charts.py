"""UI fix: dashboard bars tell Completed from Ready - Notified in both themes and show counts.
Phase 14: the groups are the readiness categories (engine.categories)."""

import pytest

from cutover.ui import charts

PROGRESS = [
    {"phase": "Tech Cutover", "completed": 3, "unassigned": 1, "ready_notified": 2, "waiting": 0, "held": 0,
     "blocked": 1, "total": 7},
    {"phase": "Data Load", "completed": 0, "unassigned": 0, "ready_notified": 4, "waiting": 5, "held": 1,
     "blocked": 0, "total": 10},
]


@pytest.mark.parametrize(("mode", "completed", "ready"), [("light", "#007a5a", "#56b4e9"),  # Phase 10 colours
                                                          ("dark", "#0aac23", "#338ced")])
def test_completed_and_ready_notified_colours_differ(mode, completed, ready):
    pal = charts.palette(mode)
    assert (pal["completed"], pal["ready_notified"]) == (completed, ready)
    fig = charts.status_by(PROGRESS, "phase", mode)
    colours = {t.legendgroup: t.marker.color for t in fig.data}
    assert colours["completed"] != colours["ready_notified"] and colours["ready_notified"] == ready
    assert len(set(colours.values())) == len(colours)  # every status group has its own colour


@pytest.mark.parametrize("mode", ["light", "dark"])
def test_counts_on_every_segment_blank_for_zero(mode):
    fig = charts.status_by(PROGRESS, "phase", mode)
    by_name = {t.legendgroup: t for t in fig.data}
    assert list(by_name["completed"].text) == ["3", ""]
    assert list(by_name["ready_notified"].text) == ["2", "4"]
    assert list(by_name["waiting"].text) == ["", "5"]
    ink = charts.palette(mode)["ink"]  # Phase 10: white or near-black per fill, >= 4.5:1
    assert all(t.textposition == "inside" and t.textfont.color == ink[t.legendgroup] for t in fig.data)
