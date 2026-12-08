"""The Phase 10 page pattern: a one-line collapsed section with a title, a count and a description.

Pages keep their headline numbers visible and put every detail in a section(). WHY a key: the
dashboard refreshes every 30 s and counts in the label change; a keyed expander keeps its
open/closed state across label changes. Labels are built from fixed strings in our own code
and integers only: plan or email text never goes into a label.

Project rule: no expander inside a section (use tabs, e.g. "Chart" | "Table", or plain elements),
except on Simulated Inbox / Simulated Teams, up to three levels: section -> task -> email, and
section -> old cycle -> task (ui/old_tests.py, ui/task_groups.py). Streamlit 1.68 allows the
nesting; the rule keeps other pages flat.

KPI tiles go in tile_row(): a wrapping row whose look (wrap, minimum width, smaller font for long
values) comes ONLY from theme.TILE_CSS, injected once by ui/app.py. Never st.columns(n) for tiles:
n equal columns cut labels and values with "..." on a narrow window.
"""

from __future__ import annotations

import streamlit as st

from cutover.ui.theme import TILE_KEY_PREFIX, TILE_LONG_KEY_PREFIX


def section_label(title: str, description: str, count: int | None = None) -> str:
    """'**Overdue** (3) · :gray[Tasks past their planned end]' (pure, tested)."""
    n = f" ({count})" if count is not None else ""
    return f"**{title}**{n} · :gray[{description}]"


def section(title: str, description: str, *, key: str, count: int | None = None, icon: str | None = None,
            expanded: bool = False):
    """A collapsed expander; use as `with section(...):`. expanded=True is an explicit, documented
    exception (CLAUDE.md): only the Dashboard's "Progress by stream" (Phase 18, client demo)."""
    return st.expander(section_label(title, description, count), expanded=expanded, key=key, icon=icon)


def tile_key(key: str, *, long_values: bool = False) -> str:
    """'kpi' -> 'tiles_kpi' (pure, tested): the prefix is what theme.TILE_CSS selects on."""
    return (TILE_LONG_KEY_PREFIX if long_values else TILE_KEY_PREFIX) + key


def tile_row(key: str, *, long_values: bool = False):
    """A row of st.metric tiles that wraps on narrow windows; use as `with tile_row("kpi"): st.metric(...)`.

    long_values=True for dates and durations: wider tiles, smaller value font, full text."""
    return st.container(horizontal=True, wrap=True, gap="small", key=tile_key(key, long_values=long_values))
