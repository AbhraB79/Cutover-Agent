"""The Dashboard's shared filter bar (Phase 19): Phase pills and the Distribution control.

Rendered ONCE, at the top of "Cutover readiness by category and stream". Both that section and "Progress by stream"
read the same selection from session_state (PHASE_KEY, DIST_KEY) through selection(), so they always agree.
Defaults: All phases, Task execution status. A blank Cutover Phase is offered as "(none)".
"""

from __future__ import annotations

import streamlit as st

from cutover.engine import stream_progress as sp
from cutover.engine.queries import TaskRow

PHASE_KEY, DIST_KEY = "dash_phase", "dash_dist"
ALL_PHASES = "All phases"
PHASE_HELP = "The plan's Cutover Phase column; (none) = tasks without a phase. Applies to both sections below."
DIST_HELP = ("Task execution status: Complete / Not started / In progress / On Hold. Review status: the plan's "
             "Reviewed column (information only). Applies to both sections below.")


# --- shared selection --------------------------------------------------------------------------------------


def phase_options(rows: list[TaskRow]) -> list[str]:
    phases, _ = sp.options(rows)
    return [ALL_PHASES, *phases, *([sp.NO_PHASE] if sp.has_blank_phase(rows) else [])]


def phase_filter(choice: str | None) -> str | None:
    """Pill value -> Filters.phase: All phases = None, "(none)" = BLANK_PHASE, else the phase."""
    if choice in (None, ALL_PHASES):
        return None
    return sp.BLANK_PHASE if choice == sp.NO_PHASE else choice


def selection() -> tuple[str | None, str]:
    """(phase filter, distribution mode) from the shared filter bar; defaults All phases, Task execution status."""
    mode = st.session_state.get(DIST_KEY) or sp.TASK_EXECUTION
    return phase_filter(st.session_state.get(PHASE_KEY)), mode if mode in sp.DISTRIBUTIONS else sp.TASK_EXECUTION


def shared_filter_bar(rows: list[TaskRow]) -> None:
    """Phase pills (hidden when no task has a phase) and the Distribution control, once, for both sections."""
    options = phase_options(rows)
    if st.session_state.get(PHASE_KEY) not in (None, *options):  # a phase that left the plan: back to All
        st.session_state.pop(PHASE_KEY, None)
    with st.container(horizontal=True, wrap=True, gap="medium", key="dash_filters"):
        if len(options) > 1:
            st.pills("Phase", options, default=ALL_PHASES, key=PHASE_KEY, help=PHASE_HELP)
        st.segmented_control("Distribution", list(sp.DISTRIBUTIONS), default=sp.TASK_EXECUTION, key=DIST_KEY,
                             help=DIST_HELP)


