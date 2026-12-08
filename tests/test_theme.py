"""Phase 10 theme: one palette in ui/theme.py and .streamlit/config.toml, accessible by test.

Status colours must stay apart for colour-blind viewers, every text-on-colour pair must
reach 4.5:1 (WCAG AA), and colour is never the only cue (icons, hatch patterns, counts).
"""

import tomllib
from itertools import pairwise
from pathlib import Path

import pytest

from color_math import CVD, contrast, delta_e
from cutover.engine.queries import GROUPS
from cutover.ui import charts, theme

CONFIG = Path(__file__).resolve().parents[1] / ".streamlit" / "config.toml"
AA = 4.5


@pytest.fixture(scope="module")
def cfg() -> dict:
    return tomllib.loads(CONFIG.read_text())["theme"]


def test_config_is_light_and_matches_theme_module(cfg):
    assert cfg["base"] == "light"
    assert cfg["backgroundColor"] == theme.BACKGROUND
    assert cfg["secondaryBackgroundColor"] == theme.SECONDARY_BACKGROUND
    assert cfg["textColor"] == theme.TEXT
    assert cfg["primaryColor"] == theme.PRIMARY
    assert cfg["borderColor"] == theme.BORDER
    assert cfg["chartCategoricalColors"] == theme.CHART_CATEGORICAL
    for name, (colour, background, text) in theme.STREAMLIT_COLORS.items():
        assert (cfg[f"{name}Color"], cfg[f"{name}BackgroundColor"], cfg[f"{name}TextColor"]) == \
            (colour, background, text), name


def test_config_has_no_secrets_section():
    """config.toml is copied into the image and committed: never put credentials in it."""
    text = CONFIG.read_text().lower()
    assert "password" not in text and "api_key" not in text and "[secrets" not in text


def test_every_status_group_has_fill_ink_text_icon():
    assert tuple(GROUPS) == theme.STATUS_ORDER  # the chart stack order IS the validated order
    for table in (theme.STATUS_FILL, theme.STATUS_INK, theme.STATUS_TEXT, theme.STATUS_ICON):
        assert set(table) == set(GROUPS)
    assert len(set(theme.STATUS_FILL.values())) == len(GROUPS)
    assert len(set(theme.STATUS_ICON.values())) == len(GROUPS)


@pytest.mark.parametrize("group", theme.STATUS_ORDER)
def test_ink_on_every_status_fill_is_aa(group):
    """The count printed on a bar segment: white or near-black, whichever passes 4.5:1."""
    assert contrast(theme.STATUS_FILL[group], theme.STATUS_INK[group]) >= AA


@pytest.mark.parametrize("group", theme.STATUS_ORDER)
@pytest.mark.parametrize("background", [theme.BACKGROUND, theme.SECONDARY_BACKGROUND])
def test_status_text_is_aa_on_both_backgrounds(group, background):
    assert contrast(theme.STATUS_TEXT[group], background) >= AA


@pytest.mark.parametrize("ink", [theme.TEXT, theme.TEXT_SECONDARY, theme.PRIMARY, theme.SERIES_1])
@pytest.mark.parametrize("background", [theme.BACKGROUND, theme.SECONDARY_BACKGROUND])
def test_body_text_and_links_are_aa(ink, background):
    assert contrast(ink, background) >= AA


@pytest.mark.parametrize("name", list(theme.STREAMLIT_COLORS))
def test_alert_text_is_aa_on_its_tint(name):
    """st.error / st.warning / st.success boxes: coloured text on a light tint of the same hue."""
    _, background, text = theme.STREAMLIT_COLORS[name]
    assert contrast(text, background) >= AA
    assert contrast(text, theme.BACKGROUND) >= AA


@pytest.mark.parametrize("kind", [None, *CVD])
def test_neighbouring_status_fills_stay_apart(kind):
    """Adjacent segments of the stacked bar: >= 15 ΔE for normal vision, >= 8 under each
    simulated colour blindness (the dataviz validator's targets)."""
    floor = 15 if kind is None else 8
    for a, b in pairwise(theme.STATUS_ORDER):
        d = delta_e(theme.STATUS_FILL[a], theme.STATUS_FILL[b], kind)
        assert d >= floor, f"{a}/{b} {kind or 'normal'}: ΔE {d:.1f} < {floor}"


def test_two_chart_series_differ_for_everyone():
    for kind in (None, *CVD):
        assert delta_e(theme.SERIES_1, theme.SERIES_2, kind) >= 15


PROGRESS = [{"phase": "Tech", "completed": 3, "ready_notified": 1, "unassigned": 2, "waiting": 1, "held": 1,
             "blocked": 1, "total": 9}]


def test_status_chart_uses_theme_and_never_colour_alone():
    fig = charts.status_by(PROGRESS, "phase", "light")
    by_group = {t.legendgroup: t for t in fig.data}
    assert list(by_group) == list(theme.STATUS_ORDER)
    for g, trace in by_group.items():
        assert trace.marker.color == theme.STATUS_FILL[g]
        assert trace.textfont.color == theme.STATUS_INK[g]
        assert trace.name.startswith(theme.STATUS_ICON[g] + " ")  # icon + word in the legend
        assert list(trace.text) == [str(PROGRESS[0][g])]  # the count is printed on the segment
        shape = trace.marker.pattern.shape if trace.marker.pattern else None
        assert (shape or None) == theme.STATUS_PATTERN.get(g), g  # Held by pause / Blocked are hatched


def test_light_chart_palette_comes_from_theme():
    pal = charts.palette("light")
    assert pal["series1"] == theme.SERIES_1 and pal["series2"] == theme.SERIES_2
    assert {g: pal[g] for g in GROUPS} == theme.STATUS_FILL
