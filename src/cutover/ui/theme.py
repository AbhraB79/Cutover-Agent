"""UI colour palette "Harbour" (Phase 10): ONE source for the Streamlit theme and the Plotly charts.

.streamlit/config.toml repeats these values (Streamlit reads only that file); tests/test_theme.py
checks that both agree and that the colours pass the accessibility rules:

- Status fills alternate dark / light in the stack order completed, ready_notified, unassigned,
  waiting, held, blocked (the Phase 14 readiness categories, engine.categories; the colours are the
  Phase 10 ones under the new keys, so every validated pair is unchanged). WHY: six colours that are all dark enough for 4.5:1 cannot be told apart by
  colour-blind viewers (deuteranopia ΔE < 2); lightness differences survive every type of colour
  blindness, so neighbours in a stacked bar stay distinct.
- Text on a fill uses STATUS_INK (white or near-black), whichever gives >= 4.5:1 (WCAG AA).
- STATUS_TEXT are darker steps for status words on the page background (>= 4.5:1).
- Colour is never the only cue: STATUS_ICON goes into legends, Held by pause / Blocked bars are
  hatched (STATUS_PATTERN), counts are printed on segments and every chart has a table view.

Hues are based on the Okabe-Ito colour-blind-safe set, deepened where needed for contrast.
"""

from __future__ import annotations

NAME = "Harbour"

INK = "#111827"  # near-black text on light fills
WHITE = "#ffffff"

BACKGROUND = "#ffffff"
SECONDARY_BACKGROUND = "#f4f6f9"
TEXT = "#1f2937"
TEXT_SECONDARY = "#4b5563"
PRIMARY = "#0067a5"
BORDER = "#d9dee5"
GRID = "#e5e7eb"

# stack order matters: adjacent pairs are what tests/test_theme.py validates
STATUS_ORDER = ("completed", "ready_notified", "unassigned", "waiting", "held", "blocked")

STATUS_FILL = {
    "completed": "#007a5a",
    "ready_notified": "#56b4e9",
    "unassigned": "#a8407e",
    "waiting": "#b8bec7",
    "held": "#e69f00",
    "blocked": "#b3261e",
}
STATUS_INK = {
    "completed": WHITE,
    "ready_notified": INK,
    "unassigned": WHITE,
    "waiting": INK,
    "held": INK,
    "blocked": WHITE,
}
STATUS_TEXT = {
    "completed": "#006b4f",
    "ready_notified": "#0067a5",
    "unassigned": "#8f3569",
    "waiting": "#4b5563",
    "held": "#8a5300",
    "blocked": "#a1221b",
}
STATUS_ICON = {
    "completed": "✔",
    "ready_notified": "✉",
    "unassigned": "?",
    "waiting": "◷",
    "held": "⏸",
    "blocked": "✖",
}
STATUS_PATTERN = {"held": "x", "blocked": "/"}  # Plotly marker.pattern.shape

# two chart series (actual vs planned, forecast vs planned): blue and vermillion
SERIES_1 = "#0067a5"
SERIES_2 = "#c45300"

# Streamlit named colours (alerts, badges, :color[text]); *_TEXT on *_BACKGROUND >= 4.5:1
STREAMLIT_COLORS = {
    "red": ("#b3261e", "#fbeaea", "#a1221b"),
    "orange": ("#e69f00", "#fdf1dc", "#8a5300"),
    "yellow": ("#c99700", "#fdf6d8", "#735600"),
    "green": ("#007a5a", "#e3f3ee", "#006b4f"),
    "blue": ("#0067a5", "#e4f0f8", "#005a90"),
    "violet": ("#a8407e", "#f6e8f0", "#8f3569"),
    "gray": ("#6b7280", "#eef0f3", "#4b5563"),
}  # name -> (color, background, text)

CHART_CATEGORICAL = [SERIES_1, "#e69f00", "#007a5a", "#a8407e", "#56b4e9", SERIES_2]

# --- KPI tiles (Dashboard layout fix) ------------------------------------------------------------
# Streamlit draws st.metric labels and values on one line and cuts them with "...". WHY CSS here and
# not on each page: ONE rule set, injected once by ui/app.py, reaches every tile row built with
# ui/layout.tile_row(). Hooks are Streamlit's own data-testid attributes and the st-key-<key> class of
# a keyed container; nothing is loaded from outside (tests/test_theme.py).
TILE_KEY_PREFIX = "tiles_"            # short values: counts, yes/no
TILE_LONG_KEY_PREFIX = "tileslong_"   # long values: dates "2026-12-09 04:34", durations "+19 h 15 min"
TILE_MIN_WIDTH = "9.5rem"             # 10 tiles -> 2 rows of 5 on a desktop window, more rows when narrower
TILE_LONG_MIN_WIDTH = "10.5rem"       # fits a full YYYY-MM-DD HH:MM at TILE_LONG_VALUE_SIZE
TILE_LONG_VALUE_SIZE = "1.3rem"       # default metric value size is 2.25rem: too wide for a date

TILE_CSS = f"""
<style>
/* every metric: labels may wrap onto two lines, values wrap instead of ending in an ellipsis */
[data-testid="stMetricLabel"], [data-testid="stMetricLabel"] *,
[data-testid="stMetricValue"], [data-testid="stMetricValue"] * {{
  white-space: normal !important;
  overflow: visible !important;
  text-overflow: clip !important;
}}
[data-testid="stMetricLabel"] p {{ line-height: 1.25; }}
/* tile rows (ui/layout.tile_row): tiles share the row and wrap below a minimum width */
[class*="st-key-{TILE_KEY_PREFIX}"] [data-testid="stElementContainer"]:has([data-testid="stMetric"]) {{
  flex: 1 1 {TILE_MIN_WIDTH};
  min-width: {TILE_MIN_WIDTH};
}}
[class*="st-key-{TILE_LONG_KEY_PREFIX}"] [data-testid="stElementContainer"]:has([data-testid="stMetric"]) {{
  flex: 1 1 {TILE_LONG_MIN_WIDTH};
  min-width: {TILE_LONG_MIN_WIDTH};
}}
/* long values (dates, durations): smaller font so the full text fits on one line */
[class*="st-key-{TILE_LONG_KEY_PREFIX}"] [data-testid="stMetricValue"],
[class*="st-key-{TILE_LONG_KEY_PREFIX}"] [data-testid="stMetricValue"] * {{
  font-size: {TILE_LONG_VALUE_SIZE} !important;
  line-height: 1.3;
}}
</style>
"""
