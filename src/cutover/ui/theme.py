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

# --- Dashboard header (Phase 16, ui/dashboard_header.py) ------------------------------------------------
# Keys: dashhero* (hero card), dashattn + dashcard_<tone>_<name> (attention cards), dashforecast_<tone>.
# The tone in the key sets the accent; the card always shows its label and a note as well (never colour
# alone). Serif "voice" = the Source Serif face Streamlit already bundles (nothing is downloaded).
FONT_VOICE = '"Source Serif", Georgia, "Times New Roman", serif'
SEGMENT_GAP = "2px"
ACCENT = {"alert": STREAMLIT_COLORS["red"][0], "ok": STREAMLIT_COLORS["green"][0],
          "warn": STREAMLIT_COLORS["orange"][0], "neutral": STREAMLIT_COLORS["gray"][0]}
CARD_MIN_WIDTH = "10rem"   # 3 attention cards side by side at ~1000 px, wrap below that
HERO_BARS_MIN_WIDTH = "18rem"
_ACCENT_RULES = "\n".join(
    f'[class*="st-key-dashcard_{tone}_"], .st-key-dashforecast_{tone} {{ border-left: 4px solid {colour} !important; }}'
    for tone, colour in ACCENT.items())

HEADER_CSS = f"""
<style>
:root {{ --font-voice: {FONT_VOICE}; }}
/* hero: ring (fixed) + bars block (grows, wraps under the ring on a narrow window) */
.st-key-dashhero_ring {{ flex: 0 0 auto; align-items: center; }}
.st-key-dashhero_bars {{ flex: 1 1 {HERO_BARS_MIN_WIDTH}; min-width: min({HERO_BARS_MIN_WIDTH}, 100%); }}
.cut-ring {{ position: relative; width: 8.5rem; height: 8.5rem; border-radius: 50%; margin: 0 auto; }}
.cut-ring::before {{ content: ""; position: absolute; inset: 0.85rem; border-radius: 50%; background: {BACKGROUND}; }}
.cut-ring-centre {{ position: absolute; inset: 0; display: flex; align-items: center; justify-content: center; }}
.cut-ring-value {{ font-family: var(--font-voice); font-size: 2rem; font-weight: 600; color: {TEXT}; }}
/* one stacked status bar: zero segments are not rendered; 2px gaps between segments */
.cut-statusbar {{ display: flex; gap: {SEGMENT_GAP}; height: 1.25rem; border-radius: 4px; overflow: hidden;
  margin: 0.25rem 0 0.5rem; }}
.cut-statusbar-empty {{ background: {GRID}; }}
.cut-seg {{ min-width: 4px; }}
.cut-hatch {{ background-image: repeating-linear-gradient(45deg, rgba(255,255,255,0.45) 0 3px, transparent 3px 7px); }}
.cut-swatch {{ display: inline-block; width: 0.8rem; height: 0.8rem; border-radius: 2px; margin-right: 0.35rem;
  vertical-align: -0.1rem; }}
/* attention cards: share the row, wrap below a minimum width; big number + one-line note */
[class*="st-key-dashcard_"] {{ flex: 1 1 {CARD_MIN_WIDTH}; min-width: {CARD_MIN_WIDTH}; }}
.cut-card-value {{ font-family: var(--font-voice); font-size: 2.25rem; line-height: 1.1; color: {TEXT}; }}
.cut-card-note {{ color: {TEXT_SECONDARY}; font-size: 0.875rem; }}
{_ACCENT_RULES}
/* forecast card: badge + note, slim bar planned -> forecast, full dates, footer */
.cut-fc-head {{ display: flex; flex-wrap: wrap; align-items: center; gap: 0.5rem; }}
.cut-badge {{ display: inline-block; padding: 0.15rem 0.6rem; border-radius: 999px; font-weight: 600;
  white-space: normal; }}
.cut-fc-note {{ color: {TEXT_SECONDARY}; font-size: 0.875rem; }}
.cut-fc-bar {{ position: relative; height: 0.5rem; margin: 0.75rem 0 0.5rem; border-radius: 4px; background: {GRID}; }}
.cut-fc-plan {{ position: absolute; left: 0; top: 0; bottom: 0; border-radius: 4px 0 0 4px; }}
.cut-fc-slip {{ position: absolute; top: 0; bottom: 0; }}
.cut-fc-mark {{ position: absolute; top: -0.25rem; bottom: -0.25rem; width: 2px; background: {TEXT}; }}
.cut-fc-dates {{ display: flex; flex-wrap: wrap; justify-content: space-between; gap: 0.25rem 1.5rem; }}
.cut-fc-k {{ color: {TEXT_SECONDARY}; font-size: 0.875rem; }}
.cut-fc-v {{ font-family: var(--font-voice); font-size: 1.15rem; white-space: nowrap; }}
.cut-fc-foot {{ color: {TEXT_SECONDARY}; font-size: 0.875rem; margin-top: 0.25rem; }}
/* nothing in the header ends in an ellipsis */
[class*="st-key-dash"] p, [class*="st-key-dash"] span {{ text-overflow: clip !important; }}
</style>
"""

# --- Dashboard "Progress by stream" (Phase 18, ui/stream_progress.py) -------------------------------------
# Segment colours = the readiness category colours (STATUS_FILL): Complete = completed, Not started / In
# progress = waiting, On Hold = blocked (hatched, as in the charts); Reviewed = PRIMARY, Not reviewed = waiting.
STREAM_FILL = {"complete": STATUS_FILL["completed"], "not_started": STATUS_FILL["waiting"],
               "on_hold": STATUS_FILL["blocked"], "reviewed": PRIMARY, "not_reviewed": STATUS_FILL["waiting"]}
# Column colours of the table (restyle): key -> (underline accent, badge tint, Total-row tint, text). Readiness
# category colours where they exist (STATUS_FILL / STATUS_TEXT / STREAMLIT_COLORS); teal is new. Every text is
# >= 4.5:1 on its tint, on the Total-row tint and on the page (tests/test_theme.py).
STREAM_COLS: dict[str, tuple[str, str, str, str]] = {
    "reviewed": ("#138a87", "#ddf2f1", "#c3e7e5", "#0b5f5c"),                               # teal (new)
    "complete": (STATUS_FILL["completed"], STREAMLIT_COLORS["green"][1], "#cce9de", STATUS_TEXT["completed"]),
    "not_started": (STATUS_FILL["waiting"], STREAMLIT_COLORS["gray"][1], "#dfe2e8", STATUS_TEXT["waiting"]),
    "on_hold": (STATUS_FILL["blocked"], STREAMLIT_COLORS["red"][1], "#f6d6d4", STATUS_TEXT["blocked"]),
    "total": ("#6b7280", SECONDARY_BACKGROUND, "#e2e6ec", TEXT),                            # neutral
    "pending": (STREAMLIT_COLORS["orange"][0], STREAMLIT_COLORS["orange"][1], "#f8e2bd", "#7a4a00"),  # amber
    "due": (STREAMLIT_COLORS["blue"][0], STREAMLIT_COLORS["blue"][1], "#cfe3f2", STREAMLIT_COLORS["blue"][2]),
}
# wide enough for each bold header word + its dot + the indent (headers never spill into the next column)
STREAM_WIDTHS = {"dist": "6.25rem", "reviewed": "6.25rem", "complete": "5.5rem", "not_started": "6.75rem",
                 "on_hold": "5.25rem", "total": "4.5rem", "pending": "5.25rem", "due": "5.5rem"}
STREAM_MIN_WIDTH = "52rem"  # below this the table scrolls sideways inside its card (nothing is cut)
STREAM_NEUTRAL = ("#6b7280", SECONDARY_BACKGROUND, TEXT)  # Stream / Distribution header tabs: dot, tint, text
STREAM_INDENT = "0.5rem"  # one left indent for header text, pills and numbers: values sit under their header
# only the shared Phase pills (Phase 19, ui/dash_filters.py) and the Category pills of Progress by stream
FILTER_PILL_KEYS = ("dash_phase", "sp_category")
_col_rules = "\n".join(
    f".cut-sp th.cut-sp-c-{k} {{ background: {tint}; color: {text}; border-bottom: 2px solid {accent}; }}\n"
    f".cut-sp th.cut-sp-c-{k} > span::before {{ background: {accent}; }}\n"
    f".cut-sp td.cut-sp-c-{k} .cut-sp-badge {{ background: {tint}; color: {text}; }}\n"
    f".cut-sp tr.cut-sp-total td.cut-sp-c-{k} .cut-sp-badge {{ background: {strong}; }}"
    for k, (accent, tint, strong, text) in STREAM_COLS.items())
_width_rules = "\n".join(f".cut-sp col.cut-sp-w-{k} {{ width: {w}; }}" for k, w in STREAM_WIDTHS.items())
_pill_scope = [f".st-key-{k}" for k in FILTER_PILL_KEYS]
_pill = ", ".join(f'{sc} [data-testid="stBaseButton-pills"], {sc} [data-testid="stBaseButton-pillsActive"]'
                  for sc in _pill_scope)
_pill_active = ", ".join(f'{sc} [data-testid="stBaseButton-pillsActive"]' for sc in _pill_scope)
_pill_cycle = "\n".join(
    ", ".join(f'{sc} button[data-testid="stBaseButton-pills"]:nth-child({len(CHART_CATEGORICAL)}n + {i + 2})'
              for sc in _pill_scope) + f" {{ border-color: {c} !important; }}"
    for i, c in enumerate(CHART_CATEGORICAL))  # "All" (the first pill) keeps the neutral outline
STREAM_CSS = f"""
<style>
.cut-sp-wrap {{ overflow-x: auto; }}
.cut-sp {{ width: 100%; min-width: {STREAM_MIN_WIDTH}; table-layout: fixed; border-collapse: separate;
  border-spacing: 0; font-variant-numeric: tabular-nums; font-size: 0.875rem; }}
/* header cells: soft tinted tabs (rounded top), bold dark text, a coloured dot, the 2px underline; text top- and
   left-aligned with one indent, so one- and two-line headers start on the same line above their values */
.cut-sp th {{ text-align: left; vertical-align: top; font-weight: 700; font-size: 0.8125rem;
  padding: 0.4rem 0.3rem 0.4rem {STREAM_INDENT}; border-left: 3px solid {BACKGROUND}; border-radius: 6px 6px 0 0;
  background: {STREAM_NEUTRAL[1]}; color: {STREAM_NEUTRAL[2]}; border-bottom: 2px solid {STREAM_NEUTRAL[0]};
  white-space: normal; overflow-wrap: break-word; }}
.cut-sp th > span {{ display: flex; align-items: flex-start; justify-content: flex-start; min-height: 2.5em;
  line-height: 1.25; }}
.cut-sp th > span::before {{ content: ""; flex: none; width: 0.5rem; height: 0.5rem; border-radius: 50%;
  margin: 0.3em 0.35rem 0 0; background: {STREAM_NEUTRAL[0]}; }}
/* data and total rows: left-aligned under the header, same indent and the same 3px left border */
.cut-sp td {{ text-align: left; vertical-align: middle; padding: 0.35rem 0.3rem 0.35rem {STREAM_INDENT};
  border-left: 3px solid transparent; border-bottom: 1px solid {GRID}; color: {TEXT}; white-space: nowrap; }}
.cut-sp td.cut-sp-c-stream {{ white-space: normal; overflow-wrap: anywhere; }}
.cut-sp td.cut-sp-c-dist {{ padding-right: {STREAM_INDENT}; }}
{_width_rules}
.cut-sp-badge {{ display: inline-block; min-width: 1.9rem; padding: 0.1rem 0.55rem; border-radius: 999px;
  font-weight: 600; line-height: 1.4; }}
.cut-sp-rev .cut-sp-dot {{ opacity: 0.6; }}
.cut-sp-rev .cut-sp-pct {{ font-size: 0.8em; font-weight: 500; opacity: 0.85; }}
.cut-sp-zero {{ color: {TEXT_SECONDARY}; }}
{_col_rules}
.cut-sp tr.cut-sp-total td {{ font-weight: 700; background: {SECONDARY_BACKGROUND}; border-top: 2px solid {BORDER};
  border-bottom: none; }}
.cut-sp-bar {{ display: flex; gap: {SEGMENT_GAP}; height: 0.75rem; border-radius: 3px; overflow: hidden;
  background: {GRID}; }}
.cut-sp-legend {{ display: flex; flex-wrap: wrap; gap: 0.25rem 1rem; color: {TEXT_SECONDARY}; font-size: 0.8125rem;
  margin: 0.25rem 0 0.5rem; }}
/* Phase / Category filter pills: fully rounded, coloured outline per pill, the selected one dark and filled */
{_pill} {{ border-radius: 999px !important; border: 1.5px solid #9ca3af !important; }}
{_pill_cycle}
{_pill_active} {{ background: {TEXT} !important; border-color: {TEXT} !important; color: {WHITE} !important; }}
{_pill_active} * {{ color: {WHITE} !important; }}
</style>
"""

# --- Dashboard "Cutover readiness by category and stream" (Phase 19, ui/category_tree.py) ---------------------
# Native <details>/<summary> rows on a CSS grid with fixed columns, so Category, Stream and Total rows line up;
# the same header tabs, badges, tints and zero dash as the Progress by stream table.
TREE_EXEC_COLS = "minmax(10rem, 1fr) 6.25rem 5.5rem 6.75rem 5.25rem 4.5rem 5.25rem 5.5rem"
TREE_REVIEW_COLS = "minmax(10rem, 1fr) 6.25rem 6.25rem 6.75rem 4.5rem 6.25rem"
TREE_MIN_WIDTH = {"exec": "54rem", "review": "42rem"}  # below this the tree scrolls sideways (nothing is cut)
TREE_TASK_INDENT = "3.25rem"
_tree_cols = "\n".join(
    f".cut-tree .cut-th-{k} {{ background: {tint}; color: {text}; border-bottom: 2px solid {accent}; }}\n"
    f".cut-tree .cut-th-{k} > span::before {{ background: {accent}; }}\n"
    f".cut-tree .cut-tc-{k} .cut-sp-badge {{ background: {tint}; color: {text}; }}\n"
    f".cut-tree .cut-tree-total .cut-tc-{k} .cut-sp-badge {{ background: {strong}; }}"
    for k, (accent, tint, strong, text) in STREAM_COLS.items())
TREE_CSS = f"""
<style>
.cut-tree-wrap {{ overflow-x: auto; }}
.cut-tree {{ font-variant-numeric: tabular-nums; font-size: 0.875rem; color: {TEXT}; }}
.cut-tree-exec {{ min-width: {TREE_MIN_WIDTH["exec"]}; }}
.cut-tree-review {{ min-width: {TREE_MIN_WIDTH["review"]}; }}
.cut-tree-exec .cut-tree-row {{ display: grid; grid-template-columns: {TREE_EXEC_COLS}; align-items: center; }}
.cut-tree-review .cut-tree-row {{ display: grid; grid-template-columns: {TREE_REVIEW_COLS}; align-items: center; }}
.cut-tree-row > span {{ text-align: left; padding: 0.35rem 0.3rem 0.35rem {STREAM_INDENT};
  border-left: 3px solid transparent; white-space: nowrap; }}
.cut-tree-row > span.cut-tree-label {{ white-space: normal; overflow-wrap: anywhere; }}
/* header: the same soft tabs as the Progress by stream table, top- and left-aligned, a coloured dot */
.cut-tree-head {{ align-items: stretch !important; }}
.cut-tree-head > span.cut-tree-h {{ align-self: stretch; font-weight: 700; font-size: 0.8125rem; white-space: normal;
  border-left: 3px solid {BACKGROUND}; border-radius: 6px 6px 0 0; padding: 0.4rem 0.3rem 0.4rem {STREAM_INDENT};
  overflow-wrap: break-word; }}
.cut-tree-h > span {{ display: flex; align-items: flex-start; justify-content: flex-start; min-height: 2.5em;
  line-height: 1.25; }}
.cut-tree-h > span::before {{ content: ""; flex: none; width: 0.5rem; height: 0.5rem; border-radius: 50%;
  margin: 0.3em 0.35rem 0 0; }}
.cut-tree .cut-th-neutral {{ background: {STREAM_NEUTRAL[1]}; color: {STREAM_NEUTRAL[2]};
  border-bottom: 2px solid {STREAM_NEUTRAL[0]}; }}
.cut-tree .cut-th-neutral > span::before {{ background: {STREAM_NEUTRAL[0]}; }}
/* rows: native details/summary (no Streamlit expander); a chevron shows open / closed in words' place */
.cut-tree summary {{ list-style: none; cursor: pointer; }}
.cut-tree summary::-webkit-details-marker {{ display: none; }}
.cut-tree summary:hover {{ background: {SECONDARY_BACKGROUND}; }}
.cut-tree-l1 {{ font-weight: 600; border-bottom: 1px solid {BORDER}; }}
.cut-tree-l2 {{ border-bottom: 1px solid {GRID}; }}
.cut-tree-l2 .cut-tree-label {{ padding-left: calc({STREAM_INDENT} + 1.25rem) !important; }}
.cut-tree-name::before {{ content: "\\25B8"; display: inline-block; width: 1rem; color: {TEXT_SECONDARY}; }}
details[open] > summary .cut-tree-label > .cut-tree-name::before {{ content: "\\25BE"; }}
.cut-tree-dist .cut-sp-bar {{ margin-right: 0.25rem; }}
/* level 3: the stream's tasks */
.cut-tree-tasks {{ margin: 0.25rem 0 0.5rem {TREE_TASK_INDENT}; width: calc(100% - {TREE_TASK_INDENT});
  table-layout: fixed; border-collapse: collapse; font-size: 0.8125rem; }}
.cut-tree-tasks th {{ text-align: left; font-weight: 600; color: {TEXT_SECONDARY}; padding: 0.25rem 0.4rem;
  border-bottom: 1px solid {BORDER}; }}
.cut-tree-tasks td {{ text-align: left; padding: 0.25rem 0.4rem; border-bottom: 1px solid {GRID}; vertical-align: top;
  white-space: normal; overflow-wrap: anywhere; }}
.cut-tree-tasks th:nth-child(1) {{ width: 8rem; }}
.cut-tree-tasks th:nth-child(3) {{ width: 11rem; }}
.cut-tree-tasks th:nth-child(4) {{ width: 9.5rem; }}
.cut-tree-tasks th:nth-child(5) {{ width: 5rem; }}
.cut-tree-tasks th:nth-child(6) {{ width: 8.5rem; }}
.cut-tree-tasks td.cut-tree-end {{ white-space: nowrap; }}
.cut-tree-total {{ font-weight: 700; background: {SECONDARY_BACKGROUND}; border-top: 2px solid {BORDER}; }}
.cut-tree-total .cut-tree-label {{ padding-left: calc({STREAM_INDENT} + 1rem) !important; }}
{_tree_cols}
</style>
"""

PAGE_CSS = TILE_CSS + HEADER_CSS + STREAM_CSS + TREE_CSS  # injected ONCE by ui/app.py
