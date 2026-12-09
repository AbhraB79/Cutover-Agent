"""Dashboard "Cutover readiness by category and stream" (Phase 19): shared filter bar + a 3-level tree.

Read-only. Counts come from engine.stream_progress.category_tree() (the shared Phase 14 classifier, the Phase 18
mapping); this module only draws them. Cutover Manager and Leadership only, checked in code before anything
is read (render_category_tree).

Shared filter bar (ui/dash_filters.py): rendered ONCE, at the top of this section; "Progress by stream" reads the
same Phase and Distribution selection from session_state, so the two sections always agree.

No nested expanders (CLAUDE.md): the section is ONE Phase 10 expander; the tree inside it is a single st.html
block of native <details>/<summary> elements (Category -> Stream -> tasks), not Streamlit expanders. Python sets
the `open` attribute from session_state (Expand all / Collapse all). The HTML holds only our own labels, numbers
and dates; plan text (category, stream, task name, assignee) is html-escaped (and Streamlit's sanitiser runs).
"""

from __future__ import annotations

from datetime import datetime, tzinfo
from html import escape

import streamlit as st

from cutover.engine import stream_progress as sp
from cutover.engine.access import Principal
from cutover.engine.categories import LABEL
from cutover.engine.queries import TaskRow
from cutover.ui import stream_progress as ui_sp
from cutover.ui import theme
from cutover.ui.dash_filters import selection, shared_filter_bar
from cutover.ui.layout import section
from cutover.ui.task_groups import natural_key

TITLE = "Cutover readiness by category and stream"
DESCRIPTION = "The plan's Category, then each stream, then its tasks"
OPEN_KEY = "dash_tree_open"  # Expand all (True) / Collapse all (False, the initial state)
CATEGORY_NOTE = "Category is the plan's Category column (information only), not the Readiness categories."

# (column key, header, colour key in theme.STREAM_COLS) per Distribution mode; the label column comes first
EXEC_COLUMNS = (("complete", sp.COMPLETE_LABEL, "complete"), ("not_started", sp.NOT_STARTED_LABEL, "not_started"),
                ("on_hold", sp.ON_HOLD_LABEL, "on_hold"), ("total", "Total", "total"),
                ("pending", "Pending", "pending"), ("due", None, "due"))
REVIEW_COLUMNS = (("reviewed", sp.REVIEWED_LABEL, "reviewed"), ("not_reviewed", sp.NOT_REVIEWED_LABEL, "not_started"),
                  ("total", "Total", "total"), ("pct_reviewed", "% reviewed", "reviewed"))
TASK_HEADERS = ("Task ID", "Task", "Assignee", "Status", "Reviewed", "Planned end")


def _e(value: object) -> str:
    return escape(str(value), quote=True)


# --- the tree as HTML (pure, tested) --------------------------------------------------------------------------


def columns(mode: str, window_min: int) -> list[tuple[str, str, str]]:
    cols = REVIEW_COLUMNS if mode == sp.REVIEW_STATUS else EXEC_COLUMNS
    return [(k, h if h is not None else sp.due_label(window_min), c) for k, h, c in cols]


def _value(row: sp.StreamRow, key: str) -> str:
    if key == "pct_reviewed":
        pct = round(row.reviewed_pct)
        return ui_sp.badge(0) if not pct else f'<span class="cut-sp-badge">{pct}%</span>'
    n = {"complete": row.complete, "not_started": row.not_started, "on_hold": row.on_hold, "total": row.total,
         "pending": row.pending, "due": row.due_soon, "reviewed": row.reviewed, "not_reviewed": row.not_reviewed}[key]
    return ui_sp.badge(n)


def _cells(label_html: str, row: sp.StreamRow, mode: str, window_min: int) -> str:
    cells = [f'<span class="cut-tree-label">{label_html}</span>',
             f'<span class="cut-tree-dist">{ui_sp.bar_html(row, mode)}</span>']
    cells += [f'<span class="cut-tree-c cut-tc-{colour}">{_value(row, key)}</span>'
              for key, _, colour in columns(mode, window_min)]
    return "".join(cells)


def _head(mode: str, window_min: int) -> str:
    first = _e(ui_sp.header_text("Category / Stream"))
    cells = [f'<span class="cut-tree-h cut-th-neutral"><span>{first}</span></span>',
             f'<span class="cut-tree-h cut-th-neutral"><span>Distribution</span></span>']
    cells += [f'<span class="cut-tree-h cut-th-{colour}"><span>{_e(ui_sp.header_text(h))}</span></span>'
              for _, h, colour in columns(mode, window_min)]
    return f'<div class="cut-tree-row cut-tree-head" role="row">{"".join(cells)}</div>'


def _fmt(dt: datetime | None, tz: tzinfo) -> str:
    return dt.astimezone(tz).strftime("%Y-%m-%d %H:%M") if dt else "no planned end"


def tasks_html(tasks: tuple[TaskRow, ...], tz: tzinfo) -> str:
    """Level 3: the stream's tasks in natural task-ID order. Status = the Readiness category label (+ its icon)."""
    head = "".join(f"<th>{_e(h)}</th>" for h in TASK_HEADERS)
    body = []
    for t in sorted(tasks, key=lambda r: natural_key(r.task_id)):
        status = f"{theme.STATUS_ICON[t.group]} {LABEL[t.group]}"
        body.append(f'<tr><td class="cut-tree-tid">{_e(t.task_id)}</td><td>{_e(t.name)}</td>'
                    f'<td>{_e(t.owner or "-")}</td><td>{_e(status)}</td><td>{"Yes" if t.reviewed else "No"}</td>'
                    f'<td class="cut-tree-end">{_e(_fmt(t.planned_end, tz))}</td></tr>')
    return f'<table class="cut-tree-tasks"><thead><tr>{head}</tr></thead><tbody>{"".join(body)}</tbody></table>'


def tree_html(tree: sp.CategoryTree, mode: str, tz: tzinfo, *, open_all: bool = False) -> str:
    """Category -> Stream -> tasks as nested <details>; open_all sets `open` on every level (Expand all)."""
    w = tree.window_min
    attr = " open" if open_all else ""
    mode_cls = "cut-tree-review" if mode == sp.REVIEW_STATUS else "cut-tree-exec"
    parts = [_head(mode, w)]
    for cat in tree.categories:
        streams = []
        for node in cat.streams:
            label = f'<span class="cut-tree-name">{_e(node.row.stream)}</span>'
            streams.append(f'<details class="cut-tree-stream"{attr}><summary class="cut-tree-row cut-tree-l2">'
                           f'{_cells(label, node.row, mode, w)}</summary>{tasks_html(node.tasks, tz)}</details>')
        label = f'<span class="cut-tree-name">{_e(cat.category)}</span>'
        parts.append(f'<details class="cut-tree-cat"{attr}><summary class="cut-tree-row cut-tree-l1">'
                     f'{_cells(label, cat.row, mode, w)}</summary>{"".join(streams)}</details>')
    parts.append(f'<div class="cut-tree-row cut-tree-total">{_cells(_e(sp.TOTAL), tree.total, mode, w)}</div>')
    return f'<div class="cut-tree-wrap"><div class="cut-tree {mode_cls}">{"".join(parts)}</div></div>'


# --- Streamlit ------------------------------------------------------------------------------------------------


def render_category_tree(principal: Principal, rows: list[TaskRow], now: datetime, window_min: int,
                         tz: tzinfo) -> None:
    """Cutover Manager and Leadership only (checked here, before anything is read or drawn). Open by default:
    the section shows the category rows; streams and tasks open with Expand all or a click."""
    if principal.role not in sp.ROLES:
        return
    with section(TITLE, DESCRIPTION, key="sec_dash_tree", icon=":material/account_tree:", expanded=True):
        shared_filter_bar(rows)
        st.caption(CATEGORY_NOTE)
        with st.container(horizontal=True, gap="small", key="dash_tree_buttons"):
            if st.button("Expand all", key="dash_tree_expand", icon=":material/unfold_more:"):
                st.session_state[OPEN_KEY] = True
            if st.button("Collapse all", key="dash_tree_collapse", icon=":material/unfold_less:"):
                st.session_state[OPEN_KEY] = False
        phase, mode = selection()
        tree = sp.category_tree(rows, now, window_min, phase)
        if not tree.categories:
            st.caption("No task matches this phase.")
            return
        st.html(ui_sp.legend_html(mode))
        st.html(tree_html(tree, mode, tz, open_all=bool(st.session_state.get(OPEN_KEY, False))))
        note = ui_sp.footnote(tree)
        if note:
            st.caption(note)
