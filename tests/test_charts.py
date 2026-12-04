"""UI fix: dashboard bars tell Completed from Ready in both themes and show counts."""

import pytest

from cutover.ui import charts

PROGRESS = [
    {"phase": "Tech Cutover", "completed": 3, "in_progress": 1, "ready": 2, "waiting": 0, "on_hold": 0,
     "blocked": 1, "total": 7},
    {"phase": "Data Load", "completed": 0, "in_progress": 0, "ready": 4, "waiting": 5, "on_hold": 1,
     "blocked": 0, "total": 10},
]


@pytest.mark.parametrize(("mode", "completed", "ready"), [("light", "#0aac23", "#ee7fac"),
                                                          ("dark", "#0aac23", "#e24d8b")])
def test_completed_and_ready_colours_differ(mode, completed, ready):
    pal = charts.palette(mode)
    assert (pal["completed"], pal["ready"]) == (completed, ready)
    fig = charts.status_by(PROGRESS, "phase", mode)
    colours = {t.name: t.marker.color for t in fig.data}
    assert colours["Completed"] != colours["Ready"] and colours["Ready"] == ready
    assert len(set(colours.values())) == len(colours)  # every status group has its own colour


@pytest.mark.parametrize("mode", ["light", "dark"])
def test_counts_on_every_segment_blank_for_zero(mode):
    fig = charts.status_by(PROGRESS, "phase", mode)
    by_name = {t.name: t for t in fig.data}
    assert list(by_name["Completed"].text) == ["3", ""]
    assert list(by_name["Ready"].text) == ["2", "4"]
    assert list(by_name["Waiting"].text) == ["", "5"]
    assert all(t.textposition == "inside" and t.textfont.color == "#ffffff" for t in fig.data)


def test_ladder_bars_show_counts():
    stages = list(charts.LADDER_STAGES)
    fig = charts.ladder_bars({stages[0]: 3, stages[2]: 1}, "light")
    texts = list(fig.data[0].text)
    assert texts[0] == "3" and texts[2] == "1" and texts[1] == ""
