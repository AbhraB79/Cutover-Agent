"""UI fix: dashboard bars tell Completed from Ready in both themes and show counts."""

import pytest

from cutover.ui import charts

PROGRESS = [
    {"phase": "Tech Cutover", "completed": 3, "in_progress": 1, "ready": 2, "waiting": 0, "on_hold": 0,
     "blocked": 1, "total": 7},
    {"phase": "Data Load", "completed": 0, "in_progress": 0, "ready": 4, "waiting": 5, "on_hold": 1,
     "blocked": 0, "total": 10},
]


@pytest.mark.parametrize(("mode", "completed", "ready"), [("light", "#007a5a", "#a8407e"),  # Phase 10 theme
                                                          ("dark", "#0aac23", "#e24d8b")])
def test_completed_and_ready_colours_differ(mode, completed, ready):
    pal = charts.palette(mode)
    assert (pal["completed"], pal["ready"]) == (completed, ready)
    fig = charts.status_by(PROGRESS, "phase", mode)
    colours = {t.legendgroup: t.marker.color for t in fig.data}
    assert colours["completed"] != colours["ready"] and colours["ready"] == ready
    assert len(set(colours.values())) == len(colours)  # every status group has its own colour


@pytest.mark.parametrize("mode", ["light", "dark"])
def test_counts_on_every_segment_blank_for_zero(mode):
    fig = charts.status_by(PROGRESS, "phase", mode)
    by_name = {t.legendgroup: t for t in fig.data}
    assert list(by_name["completed"].text) == ["3", ""]
    assert list(by_name["ready"].text) == ["2", "4"]
    assert list(by_name["waiting"].text) == ["", "5"]
    ink = charts.palette(mode)["ink"]  # Phase 10: white or near-black per fill, >= 4.5:1
    assert all(t.textposition == "inside" and t.textfont.color == ink[t.legendgroup] for t in fig.data)
