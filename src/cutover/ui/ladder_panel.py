"""Shared Streamlit panel: pick ONE overdue task, see its own follow-up ladder as a step timeline.

Used by the Dashboard "Follow-up ladder" section and the Readiness "Follow-ups" tab, so both
always show the same thing. Read-only: data comes from ui/ladder_view.py (which enforces the
viewer's scope); plan text is escaped; status is a word + icon + colour, never colour alone.
"""

from __future__ import annotations

from datetime import datetime

import streamlit as st
from sqlalchemy.orm import Session

from cutover.config import Settings
from cutover.engine.access import Principal
from cutover.engine.queries import TaskRow
from cutover.ui.common import get_readonly_engine, md_escape
from cutover.ui.ladder_view import DONE, HELD, NEXT, PENDING, SKIPPED, load_ladder, overdue_options
from cutover.ui.layout import tile_row

# Streamlit named colours, themed in .streamlit/config.toml (ui/theme.py STREAMLIT_COLORS)
BADGE = {DONE: ("green", "✔"), NEXT: ("blue", "▶"), PENDING: ("gray", "◷"), SKIPPED: ("orange", "⊘"),
         HELD: ("red", "⏸")}
NO_OVERDUE = "No overdue tasks in your view."


def badge(state: str) -> str:
    color, icon = BADGE[state]
    return f":{color}-background[{icon} {state}]"


def render_ladder(principal: Principal, rows: list[TaskRow], now: datetime, settings: Settings, *,
                  paused: bool, key: str) -> None:
    options = overdue_options(rows)
    if not options:
        st.caption(NO_OVERDUE)
        return
    by_id = {r.task_id: r for r in options}
    ids = list(by_id)
    if st.session_state.get(key) not in by_id:  # selected task no longer overdue: fall back to the worst one
        st.session_state.pop(key, None)
    pick = st.selectbox("Overdue task (most minutes late first)", ids, key=key,
                        format_func=lambda t: f"{t} · {by_id[t].name} · {by_id[t].minutes_late} min late")
    tz_name = settings.timezone

    def fmt(dt: datetime | None) -> str:
        return f"{dt:%Y-%m-%d %H:%M}" if dt else "unknown"

    with Session(get_readonly_engine()) as s:
        view = load_ladder(s, principal, by_id[pick], now, settings, paused=paused)

    st.markdown(f"**{md_escape(view.task_id)}** · {md_escape(view.name)} · status: {md_escape(view.status)}")
    with tile_row(f"{key}_tiles", long_values=True):
        st.metric("Task planned end" + (" (derived)" if view.planned_end_derived else ""), fmt(view.planned_end))
        st.metric("Task minutes late", view.minutes_late)
        st.metric("Reply delayed next step", "Yes" if view.reply_delayed else "No")
    st.caption(f"Assignee: {md_escape(view.assignee)} · Reply: {md_escape(view.reply_note)} · "
               f"times in {tz_name} (simulated)")
    if view.paused:
        st.warning("⏸ Global pause is on: no follow-up step is sent until the Cutover Manager resumes.")

    for i, step in enumerate(view.steps):
        with st.container(border=True, key=f"{key}_step_{i}"):
            left, right = st.columns([1, 4])
            left.markdown(badge(step.state))
            parts = [f"**{step.label}**"]
            if step.state == DONE:
                parts.append(f"sent {fmt(step.when)}")
            elif step.state == NEXT:
                parts.append(f"due {fmt(step.when)}")
            elif step.state == SKIPPED:
                parts.append(f"at {fmt(step.when)}")
            elif step.when is not None:
                parts.append(f"scheduled {fmt(step.when)}")
            if step.who:
                parts.append(f"to {md_escape(step.who)}")
            if step.note:
                parts.append(f":gray[{md_escape(step.note)}]")
            right.markdown(" · ".join(parts))
