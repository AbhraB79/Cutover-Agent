"""Dashboard layout fix: KPI tiles never truncated, one "Progress %" label everywhere.

Phase 16: the Dashboard's top KPI and forecast tile rows became the header (ui/dashboard_header.py,
tests/test_dashboard_header.py); the tile rows remain for every other tile.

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

DATE = re.compile(r"^(≥ )?\d{4}-\d{2}-\d{2} \d{2}:\d{2}(:\d{2})?$")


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


def test_tile_key_prefixes():
    assert tile_key("kpi") == f"{TILE_KEY_PREFIX}kpi" == "tiles_kpi"
    assert tile_key("forecast", long_values=True) == f"{TILE_LONG_KEY_PREFIX}forecast" == "tileslong_forecast"


@pytest.mark.parametrize("page", ["dashboard.py", "readiness.py", "plan.py", "status.py", "test_lab.py"])
def test_every_tile_is_in_a_shared_tile_row(ui, page):
    """Every page: no tile outside tile_row(), and every date tile in a long-value row (smaller font).
    The Dashboard header has no st.metric (Phase 16); its lower tiles (ladder, digest) still use tile rows."""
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
    shown = [m.value for m in at.markdown]
    assert f"**{PROGRESS_LABEL}**" in shown  # the header's progress ring title (Phase 16)
    assert not [v for v in shown if v.startswith("**Complete")]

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
