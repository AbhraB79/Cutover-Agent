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


def test_stream_bar_uses_theme_and_never_colour_alone():
    """Phase 18 (replaces the Phase 10 status_by chart check): the Progress by stream bar takes the readiness
    category colours, hatches On Hold, labels every segment and keeps every count in its own column."""
    from cutover.engine.stream_progress import REVIEW_STATUS, TASK_EXECUTION, StreamRow
    from cutover.ui import stream_progress as ui_sp

    assert theme.STREAM_FILL["complete"] == theme.STATUS_FILL["completed"]
    assert theme.STREAM_FILL["not_started"] == theme.STATUS_FILL["waiting"]
    assert theme.STREAM_FILL["on_hold"] == theme.STATUS_FILL["blocked"]
    row = StreamRow("Finance", complete=3, not_started=2, on_hold=1, reviewed=4)
    segs = ui_sp.segments(row, TASK_EXECUTION)
    assert [(label, n, hatched) for label, n, _, hatched in segs] == [
        ("Complete", 3, False), ("Not started / In progress", 2, False), ("On Hold", 1, True)]
    html = ui_sp.bar_html(row, TASK_EXECUTION)
    for label, n, fill, _ in segs:
        assert f'title="{label}: {n} of 6"' in html and fill in html
    assert html.count("cut-hatch") == 1 and 'role="img"' in html
    review = ui_sp.bar_html(row, REVIEW_STATUS)
    assert 'title="Reviewed: 4 of 6"' in review and 'title="Not reviewed: 2 of 6"' in review


def test_light_chart_palette_comes_from_theme():
    pal = charts.palette("light")
    assert pal["series1"] == theme.SERIES_1 and pal["series2"] == theme.SERIES_2
    assert {g: pal[g] for g in GROUPS} == theme.STATUS_FILL


def test_tile_css_shows_labels_and_values_in_full():
    """Dashboard layout fix: ONE CSS block (ui/app.py injects it) for every tile row."""
    css = theme.TILE_CSS
    assert css.strip().startswith("<style>") and css.strip().endswith("</style>")
    for hook in ('[data-testid="stMetricLabel"]', '[data-testid="stMetricValue"]'):
        assert hook in css
    assert "white-space: normal" in css and "text-overflow: clip" in css  # no ellipsis, labels wrap
    assert f'st-key-{theme.TILE_KEY_PREFIX}' in css and f'st-key-{theme.TILE_LONG_KEY_PREFIX}' in css
    assert f"min-width: {theme.TILE_MIN_WIDTH}" in css and f"min-width: {theme.TILE_LONG_MIN_WIDTH}" in css
    assert f"font-size: {theme.TILE_LONG_VALUE_SIZE}" in css  # smaller font for dates and durations
    assert not theme.TILE_KEY_PREFIX.startswith(theme.TILE_LONG_KEY_PREFIX)
    assert theme.TILE_LONG_KEY_PREFIX.find(theme.TILE_KEY_PREFIX) == -1  # selectors never match each other


def test_tile_css_loads_nothing_and_runs_nothing():
    css = theme.TILE_CSS.lower()
    for bad in ("url(", "@import", "<script", "javascript:", "expression("):
        assert bad not in css, bad


def test_page_css_is_injected_once_by_the_router():
    """Phase 16: PAGE_CSS = tile rows + Dashboard header (+ Phase 18 stream table, Phase 19 tree), one injection."""
    assert theme.PAGE_CSS == theme.TILE_CSS + theme.HEADER_CSS + theme.STREAM_CSS + theme.TREE_CSS
    app = (CONFIG.parents[1] / "src" / "cutover" / "ui" / "app.py").read_text()
    assert app.count("st.html(PAGE_CSS)") == 1 and "st.html(TILE_CSS)" not in app
    ui_dir = CONFIG.parents[1] / "src" / "cutover" / "ui"
    others = [p.name for p in ui_dir.rglob("*.py")
              if p.name not in ("app.py", "theme.py") and "<style" in p.read_text()]
    assert not others, f"tile CSS belongs in ui/theme.py only: {others}"


def test_header_css_voice_gaps_accents_and_no_ellipsis():
    css = theme.HEADER_CSS
    assert css.strip().startswith("<style>") and css.strip().endswith("</style>")
    assert "--font-voice" in css and "serif" in theme.FONT_VOICE and "var(--font-voice)" in css
    assert theme.SEGMENT_GAP == "2px" and f"gap: {theme.SEGMENT_GAP}" in css
    for tone in ("alert", "ok", "warn", "neutral"):
        assert f'st-key-dashcard_{tone}_' in css and f".st-key-dashforecast_{tone}" in css
    assert theme.ACCENT["alert"] == theme.STREAMLIT_COLORS["red"][0]
    assert theme.ACCENT["ok"] == theme.STREAMLIT_COLORS["green"][0]
    assert "text-overflow: ellipsis" not in css and "text-overflow: clip" in css
    lowered = css.lower()
    for bad in ("url(", "@import", "<script", "javascript:", "expression("):
        assert bad not in lowered, bad


def test_header_badge_colours_are_aa():
    """The forecast badge uses a Streamlit colour pair (text on its tint), already >= 4.5:1."""
    from cutover.ui.dashboard_header import TONE_COLOR

    for name in TONE_COLOR.values():
        _, background, text = theme.STREAMLIT_COLORS[name]
        assert contrast(text, background) >= AA, name


def test_stream_css_tabular_numbers_wrapping_and_nothing_loaded():
    css = theme.STREAM_CSS
    assert "font-variant-numeric: tabular-nums" in css and f"gap: {theme.SEGMENT_GAP}" in css
    assert "overflow-wrap: anywhere" in css and "text-overflow: ellipsis" not in css
    lowered = css.lower()
    for bad in ("url(", "@import", "<script", "javascript:", "expression("):
        assert bad not in lowered, bad



def test_stream_table_colours_reuse_readiness_and_are_aa():
    """Restyle: header text on the page, badge text on its tint and on the stronger Total-row tint all >= 4.5:1."""
    cols = theme.STREAM_COLS
    assert set(cols) == {"reviewed", "complete", "not_started", "on_hold", "total", "pending", "due"}
    assert cols["complete"][0] == theme.STATUS_FILL["completed"]
    assert cols["complete"][3] == theme.STATUS_TEXT["completed"]
    assert cols["not_started"][0] == theme.STATUS_FILL["waiting"]
    assert cols["on_hold"][0] == theme.STATUS_FILL["blocked"] and cols["on_hold"][3] == theme.STATUS_TEXT["blocked"]
    for key, (_, tint, strong, text) in cols.items():
        for bg in (theme.BACKGROUND, tint, strong, theme.SECONDARY_BACKGROUND):
            assert contrast(text, bg) >= AA, (key, text, bg)


def test_stream_css_badges_widths_and_scoped_filter_pills():
    css = theme.STREAM_CSS
    assert "table-layout: fixed" in css and f"min-width: {theme.STREAM_MIN_WIDTH}" in css
    assert "border-radius: 999px" in css and "text-align: left" in css and "min-height: 2.5em" in css
    for key in theme.STREAM_COLS:
        assert f"th.cut-sp-c-{key}" in css and f"tr.cut-sp-total td.cut-sp-c-{key} .cut-sp-badge" in css
    pill_lines = [ln for ln in css.splitlines() if "stBaseButton-pills" in ln]
    assert pill_lines and "stBaseButton-pillsActive" in css
    for ln in pill_lines:  # never restyles other pills (Readiness, Chat, ...)
        parts = [p for p in ln.split("{")[0].split(",") if "stBaseButton" in p]
        assert all(".st-key-dash_phase " in p or ".st-key-sp_category " in p for p in parts), ln  # Phase 19 keys



def test_stream_header_tabs_and_left_top_alignment():
    """Follow-up restyle: tinted header tabs with a dot, text top- and left-aligned with one indent; data and total
    rows left-aligned with the same indent, so each header sits above its values."""
    css = theme.STREAM_CSS
    th = css.split(".cut-sp th {{".replace("{{", "{"))[1].split("}")[0]
    td = css.split(".cut-sp td {{".replace("{{", "{"))[1].split("}")[0]
    assert "text-align: left" in th and "vertical-align: top" in th
    assert f"padding: 0.4rem 0.3rem 0.4rem {theme.STREAM_INDENT}" in th
    assert "border-radius: 6px 6px 0 0" in th and "font-weight: 700" in th
    assert "text-align: left" in td and f"0.35rem 0.3rem 0.35rem {theme.STREAM_INDENT}" in td
    assert "border-left: 3px solid" in th and "border-left: 3px solid transparent" in td  # same left edge
    assert "align-items: flex-start" in css and "justify-content: flex-start" in css
    assert "text-align: center" not in css  # nothing is centred any more
    for key, (accent, tint, _, text) in theme.STREAM_COLS.items():
        rule = f".cut-sp th.cut-sp-c-{key} {{ background: {tint}; color: {text}; border-bottom: 2px solid {accent}; }}"
        assert rule in css
        assert f".cut-sp th.cut-sp-c-{key} > span::before {{ background: {accent}; }}" in css  # the coloured dot
    dot, tint, text = theme.STREAM_NEUTRAL  # Stream / Distribution: neutral tab
    assert f"background: {tint}; color: {text}; border-bottom: 2px solid {dot};" in th
    assert contrast(text, tint) >= AA
