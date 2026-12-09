"""Dashboard "Progress by stream" (Phase 18 Part 2): filters, the HTML table, CSV export.

Read-only. Numbers come from engine.stream_progress (the shared Phase 14 classifier); this module only
draws them. Shown to the Cutover Manager and Leadership only: render_stream_progress() checks the role
in code before reading anything (engine.stream_progress checks it again for the export).

WHY HTML (not st.dataframe): one row per stream with a stacked distribution bar, tabular numbers and
wrapping headers. Stream / phase / category names are PLAN TEXT (untrusted): every value goes through
html.escape (and Streamlit's sanitiser) and is never interpreted. Colour is never the only cue: every
count has its own column, every bar segment a title / aria-label, and On Hold is hatched.
"""

from __future__ import annotations

from datetime import datetime
from html import escape

import streamlit as st
from sqlalchemy import Engine

from cutover.clock import Clock
from cutover.engine import stream_progress as sp
from cutover.engine.access import Principal
from cutover.engine.queries import TaskRow
from cutover.ui import theme
from cutover.ui.dash_filters import selection
from cutover.ui.guard import actor
from cutover.ui.layout import section

TITLE = "Progress by stream"
DESCRIPTION = "Task execution and review status per stream, with the tasks due soon"
CATEGORY_HELP = ("The plan's Category column (free text, information only). Not the readiness categories of the "
                 "Readiness page.")
PENDING_HELP = "Count only tasks that are not Completed, and hide streams with no pending task."
DIST_HELP = ("Task execution status: Complete / Not started / In progress / On Hold. Review status: the plan's "
             "Reviewed column (information only).")
KEY = "sp"  # widget key prefix
SHARED_NOTE = "Phase and Distribution: the filter bar of \"Cutover readiness by category and stream\" above."


def _e(value: object) -> str:
    return escape(str(value), quote=True)


def segments(row: sp.StreamRow, mode: str) -> list[tuple[str, int, str, bool]]:
    """(label, count, fill, hatched) of the non-zero segments of one row's distribution bar."""
    if mode == sp.REVIEW_STATUS:
        parts = [(sp.REVIEWED_LABEL, row.reviewed, theme.STREAM_FILL["reviewed"], False),
                 (sp.NOT_REVIEWED_LABEL, row.not_reviewed, theme.STREAM_FILL["not_reviewed"], False)]
    else:
        parts = [(sp.COMPLETE_LABEL, row.complete, theme.STREAM_FILL["complete"], False),
                 (sp.NOT_STARTED_LABEL, row.not_started, theme.STREAM_FILL["not_started"], False),
                 (sp.ON_HOLD_LABEL, row.on_hold, theme.STREAM_FILL["on_hold"], True)]
    return [p for p in parts if p[1] > 0]


def bar_html(row: sp.StreamRow, mode: str) -> str:
    parts = []
    for label, count, fill, hatched in segments(row, mode):
        title = f"{label}: {count} of {row.total}"
        cls = "cut-hatch" if hatched else ""
        parts.append(f'<div class="{cls}" title="{_e(title)}" aria-label="{_e(title)}" '
                     f'style="flex-grow: {count}; background-color: {fill}"></div>')
    summary = "; ".join(f"{label} {count}" for label, count, _, _ in segments(row, mode)) or "no tasks"
    return f'<div class="cut-sp-bar" role="img" aria-label="{_e(summary)}">{"".join(parts)}</div>'


# column key (CSS class cut-sp-c-<key>, colour in theme.STREAM_COLS) in column order; "stream" / "dist" uncoloured
COLUMNS: tuple[str, ...] = ("stream", "dist", "reviewed", "complete", "not_started", "on_hold", "total", "pending",
                            "due")
ZERO = "\u2013"  # en dash: a zero is shown muted, never as an empty-looking badge


def badge(n: int) -> str:
    """A non-zero count in a soft pill; zero as a muted en dash (aria-label keeps the number for screen readers)."""
    if not n:
        return f'<span class="cut-sp-zero" aria-label="0">{ZERO}</span>'
    return f'<span class="cut-sp-badge">{n}</span>'


def reviewed_pill(row: sp.StreamRow) -> str:
    """Count and percentage in ONE pill ('6 · 75%'), the percentage smaller and muted: never two numbers that
    could be read as each other."""
    if not row.reviewed:
        return badge(0)
    return (f'<span class="cut-sp-badge cut-sp-rev">{row.reviewed}<span class="cut-sp-dot"> \u00b7 </span>'
            f'<span class="cut-sp-pct">{row.reviewed_pct:.0f}%</span></span>')


def _cells(row: sp.StreamRow, mode: str) -> str:
    values = {"reviewed": reviewed_pill(row), "complete": badge(row.complete), "not_started": badge(row.not_started),
              "on_hold": badge(row.on_hold), "total": badge(row.total), "pending": badge(row.pending),
              "due": badge(row.due_soon)}
    cells = [f'<td class="cut-sp-c-stream">{_e(row.stream)}</td>',
             f'<td class="cut-sp-c-dist">{bar_html(row, mode)}</td>']
    cells += [f'<td class="cut-sp-c-{key}">{values[key]}</td>' for key in COLUMNS[2:]]
    return "".join(cells)


def headers(window_min: int) -> list[tuple[str, str]]:
    """(header, tooltip) in column order (COLUMNS)."""
    return [("Stream", "The plan's Stream column; blank = (No stream)."),
            ("Distribution", DIST_HELP),
            (sp.REVIEWED_LABEL, sp.HELP[sp.REVIEWED_LABEL]),
            (sp.COMPLETE_LABEL, sp.HELP[sp.COMPLETE_LABEL]),
            (sp.NOT_STARTED_LABEL, sp.HELP[sp.NOT_STARTED_LABEL]),
            (sp.ON_HOLD_LABEL, sp.HELP[sp.ON_HOLD_LABEL]),
            ("Total", sp.HELP["Total"]),
            ("Pending", sp.HELP["Pending"]),
            (sp.due_label(window_min), f"Not completed, planned end within the next {window_min} min (planned "
                                       "end from the plan, or derived by the forecast). Tasks without a planned "
                                       "end are not counted.")]


NBSP = "\u00a0"


def header_text(label: str) -> str:
    """The header as displayed: non-breaking spaces so it wraps only where it reads well. 'Due next 2 h' ->
    'Due next' / '2 h'; 'Not started / In progress' -> after the slash; 'On Hold' never splits. The label
    itself (tooltip, CSV, tests) is unchanged."""
    if label.startswith("Due next "):
        return f"Due{NBSP}next " + label.removeprefix("Due next ").replace(" ", NBSP)
    if " / " in label:
        left, right = label.split(" / ", 1)
        return left.replace(" ", NBSP) + f"{NBSP}/ " + right.replace(" ", NBSP)
    return label.replace(" ", NBSP)


def table_html(table: sp.StreamTable, mode: str) -> str:
    """The whole table as HTML (pure, tested). Every text value is escaped. Fixed column widths (colgroup);
    headers wrap to two lines of equal height; the table scrolls sideways in a narrow window (never cut)."""
    cols = "".join(f'<col class="cut-sp-w-{key}">' for key in COLUMNS)
    head = "".join(f'<th class="cut-sp-c-{key}" title="{_e(tip)}"><span>{_e(header_text(h))}</span></th>'
                   for key, (h, tip) in zip(COLUMNS, headers(table.window_min), strict=True))
    body = "".join(f"<tr>{_cells(r, mode)}</tr>" for r in table.rows)
    total = f'<tr class="cut-sp-total">{_cells(table.total, mode)}</tr>'
    return (f'<div class="cut-sp-wrap"><table class="cut-sp"><colgroup>{cols}</colgroup>'
            f"<thead><tr>{head}</tr></thead><tbody>{body}{total}</tbody></table></div>")


def legend_html(mode: str) -> str:
    row = sp.StreamRow("", complete=1, not_started=1, on_hold=1, reviewed=1)
    if mode == sp.REVIEW_STATUS:
        row = sp.StreamRow("", complete=1, not_started=1, reviewed=1)
    items = []
    for label, _, fill, hatched in segments(row, mode):
        cls = "cut-swatch cut-hatch" if hatched else "cut-swatch"
        items.append(f'<span><span class="{cls}" style="background-color: {fill}"></span>{_e(label)}</span>')
    return f'<div class="cut-sp-legend">{"".join(items)}</div>'


def footnote(table: sp.StreamTable) -> str | None:
    """'3 tasks have no planned end ...' (open tasks after the filters); None when every one has one."""
    n = table.no_planned_end
    if not n:
        return None
    return (f"{n} {'task has' if n == 1 else 'tasks have'} no planned end and "
            f"{'is' if n == 1 else 'are'} not counted in '{sp.due_label(table.window_min)}'.")


def _pick(label: str, values: tuple[str, ...], key: str, help_: str | None = None) -> str | None:
    """Pills: All + the distinct values in the data. Hidden when no task has a value (returns All)."""
    if not values:
        return None
    choice = st.pills(label, [sp.ALL, *values], default=sp.ALL, key=key, help=help_)
    return None if choice in (None, sp.ALL) else choice


def render_stream_progress(principal: Principal, rows: list[TaskRow], now: datetime, window_min: int, *,
                           engine: Engine, clock: Clock) -> None:
    """Cutover Manager and Leadership only (checked here, before anything is read or drawn)."""
    if principal.role not in sp.ROLES:
        return
    with section(TITLE, DESCRIPTION, key="sec_dash_streams", icon=":material/view_list:", expanded=True):
        # Phase 19: Phase and Distribution come from the shared filter bar (ui/dash_filters.py), rendered once
        # in "Cutover readiness by category and stream" above, so both sections always agree
        phase, mode = selection()
        _, cats = sp.options(rows)
        with st.container(horizontal=True, wrap=True, gap="medium", key="sp_filters"):
            category = _pick("Category", cats, f"{KEY}_category", CATEGORY_HELP)
            pending_only = st.toggle("Pending only", key=f"{KEY}_pending", help=PENDING_HELP)
        st.caption(SHARED_NOTE)
        table = sp.build(rows, now, window_min, sp.Filters(phase, category, pending_only))
        if not table.rows:
            st.caption("No task matches these filters.")
            return
        st.html(legend_html(mode))
        st.html(table_html(table, mode))
        note = footnote(table)
        if note:
            st.caption(note)
        st.download_button("Export CSV", sp.export_csv(principal, table), file_name="progress_by_stream.csv",
                           mime="text/csv", key=f"{KEY}_export", icon=":material/download:",
                           on_click=sp.record_export, args=(engine, principal, table, clock),
                           kwargs={"actor": actor(principal)},
                           help="The table as currently filtered. Each export is recorded in the Audit log.")
