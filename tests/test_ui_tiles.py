"""Dashboard layout fix: KPI tiles never truncated, one "Progress %" label everywhere.

Tests cannot measure pixels. They check what decides it: every st.metric on a page sits in a
shared tile row (ui/layout.tile_row, styled only by theme.TILE_CSS, tests/test_theme.py), dates
and durations sit in a long-value row, the text itself is complete, and the tiles keep their
order and labels.
"""

import re

import pytest
from sqlalchemy.orm import Session

from chat_helpers import NOW, T2, settings
from cutover.engine.access import Principal, Role
from cutover.engine.categories import PROGRESS_LABEL, progress_text
from cutover.engine.chat import TOOLS
from cutover.engine.dashboard_email import render as render_digest
from cutover.engine.queries import kpis, snapshot
from cutover.ui.layout import tile_key
from cutover.ui.theme import TILE_KEY_PREFIX, TILE_LONG_KEY_PREFIX
from test_ui_sections import _page, ui  # noqa: F401 - shared page fixture

KPI_ORDER = ["Tasks", "Progress %", "Ready - Notified", "Waiting", "Blocked", "Unassigned ready", "Held by pause",
             "Completed", "Overdue", "Critical overdue"]
FORECAST_ORDER = ["Planned end", "Forecast end", "Slip", "At risk", "Cannot forecast"]
DATE = re.compile(r"^(≥ )?\d{4}-\d{2}-\d{2} \d{2}:\d{2}(:\d{2})?$")
SLIP = re.compile(r"^[+-]?(\d+ h )?\d+ min$")


def _tiles(at) -> list[tuple[str, str, str]]:
    """(row key, label, value) for every metric, row key = key of the nearest keyed container ('' if none)."""
    out: list[tuple[str, str, str]] = []

    def walk(node, row: str) -> None:  # noqa: ANN001
        for child in getattr(node, "children", {}).values():
            if child.type == "metric":
                out.append((row, child.label, child.value))
                continue
            block_id = getattr(getattr(child, "proto", None), "id", "") or ""
            walk(child, block_id.rsplit("-", 1)[-1] if block_id else row)

    walk(at._tree, "")
    return out


def _row(at, key: str) -> list[tuple[str, str]]:
    return [(label, value) for row, label, value in _tiles(at) if row == key]


def test_tile_key_prefixes():
    assert tile_key("kpi") == f"{TILE_KEY_PREFIX}kpi" == "tiles_kpi"
    assert tile_key("forecast", long_values=True) == f"{TILE_LONG_KEY_PREFIX}forecast" == "tileslong_forecast"


def test_dashboard_kpi_tiles_in_order_and_distinct_at_a_glance(ui):
    at = _page("dashboard.py", "Leadership")
    labels = [label for label, _ in _row(at, "tiles_kpi")]
    assert labels == KPI_ORDER
    # the old "Complete" next to "Completed" both read "Com..." when cut: first words now all differ
    first = [label.split()[0][:4] for label in labels]
    assert len(first) == len(set(first)), labels
    help_ = {m.label: m.help for m in at.metric}
    assert all(help_[label] for label in KPI_ORDER), "every KPI tile keeps its help tooltip"


def test_dashboard_forecast_values_are_full_text(ui):
    at = _page("dashboard.py", "Leadership")
    tiles = dict(_row(at, "tileslong_forecast"))
    assert list(tiles) == FORECAST_ORDER
    assert DATE.match(tiles["Planned end"]) and DATE.match(tiles["Forecast end"]), tiles
    assert SLIP.match(tiles["Slip"]), tiles
    assert not any(str(v).endswith(("…", "...")) for v in tiles.values())


@pytest.mark.parametrize("page", ["dashboard.py", "readiness.py", "plan.py", "status.py", "test_lab.py"])
def test_every_tile_is_in_a_shared_tile_row(ui, page):
    """Every page: no tile outside tile_row(), and every date tile in a long-value row (smaller font)."""
    at = _page(page)
    tiles = _tiles(at)
    assert tiles, page
    outside = [(row, label) for row, label, _ in tiles if not row.startswith((TILE_KEY_PREFIX, TILE_LONG_KEY_PREFIX))]
    assert not outside, outside
    dates_in_short_rows = [(row, label, value) for row, label, value in tiles
                           if DATE.match(str(value)) and not row.startswith(TILE_LONG_KEY_PREFIX)]
    assert not dates_in_short_rows, dates_in_short_rows


def test_progress_label_is_the_same_on_dashboard_digest_and_chat(ui):
    at = _page("dashboard.py", "Leadership")
    assert PROGRESS_LABEL in [m.label for m in at.metric]
    assert "Complete" not in [m.label for m in at.metric]

    with Session(ui) as s:
        snap = snapshot(s, Principal(Role.CUTOVER_MANAGER, T2), NOW, settings())
    subject, body = render_digest(snap, settings())
    words = progress_text(kpis(snap.rows)["pct_complete"])
    assert words.startswith(PROGRESS_LABEL.removesuffix(" %")) and words.endswith("%")
    assert words in subject and f"({words})" in body
    assert "% complete" not in subject + body

    [tool] = [t for t in TOOLS if t["name"] == "progress_summary"]
    assert PROGRESS_LABEL in tool["description"] and "% complete" not in tool["description"]


def test_progress_text_shape():
    assert progress_text(40.4) == "Progress 40%"
    assert progress_text(0) == "Progress 0%"
    assert PROGRESS_LABEL == "Progress %"
