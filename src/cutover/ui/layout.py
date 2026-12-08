"""The Phase 10 page pattern: a one-line collapsed section with a title, a count and a description.

Pages keep their headline numbers visible and put every detail in a section(). WHY a key: the
dashboard refreshes every 30 s and counts in the label change; a keyed expander keeps its
open/closed state across label changes. Labels are built from fixed strings in our own code
and integers only: plan or email text never goes into a label.

Project rule: no expander inside a section (use tabs, e.g. "Chart" | "Table", or plain elements),
except on Simulated Inbox / Simulated Teams, up to three levels: section -> task -> email, and
section -> old cycle -> task (ui/old_tests.py, ui/task_groups.py). Streamlit 1.68 allows the
nesting; the rule keeps other pages flat.
"""

from __future__ import annotations

import streamlit as st


def section_label(title: str, description: str, count: int | None = None) -> str:
    """'**Overdue** (3) · :gray[Tasks past their planned end]' (pure, tested)."""
    n = f" ({count})" if count is not None else ""
    return f"**{title}**{n} · :gray[{description}]"


def section(title: str, description: str, *, key: str, count: int | None = None, icon: str | None = None):
    """A collapsed expander; use as `with section(...):`."""
    return st.expander(section_label(title, description, count), expanded=False, key=key, icon=icon)
