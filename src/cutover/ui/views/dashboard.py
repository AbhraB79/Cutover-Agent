"""Dashboard (FR-13): read-only cutover progress, refreshed every 30 seconds.

Uses the same snapshot as the chatbot (engine.queries) through a read-only database
connection, filtered for the viewer chosen in the sidebar (engine.access). Every
chart has a table view; plan text is shown as plain table cells only.
"""

from __future__ import annotations

from datetime import datetime

import pandas as pd
import streamlit as st
from sqlalchemy.orm import Session

from cutover.clock import SimulatedClock
from cutover.config import get_settings
from cutover.engine.queries import GROUP_LABEL, GROUPS, completion_curve, kpis, ladder_counts, progress_by, snapshot
from cutover.ui import charts
from cutover.ui.common import get_engine, get_readonly_engine, md_escape
from cutover.ui.viewer import viewer_sidebar

REFRESH_SECONDS = 30
settings = get_settings()
engine = get_engine()
clock = SimulatedClock(engine, settings.tz)
tz = settings.tz

st.title("Cutover dashboard")
principal = viewer_sidebar()
if principal is None:
    st.info("Pick a valid viewer in the sidebar.")
    st.stop()


def _fmt(dt: datetime | None) -> str:
    return dt.astimezone(tz).strftime("%Y-%m-%d %H:%M") if dt else ""


def _theme() -> str | None:
    try:
        return st.context.theme.type
    except AttributeError:  # older Streamlit: assume light
        return None


def _table(rows, cols: dict) -> pd.DataFrame:  # noqa: ANN001
    return pd.DataFrame([{label: fn(r) for label, fn in cols.items()} for r in rows])


@st.fragment(run_every=REFRESH_SECONDS)
def render() -> None:
    now = clock.now()
    with Session(get_readonly_engine()) as s:
        snap = snapshot(s, principal, now, settings)
    rows, mode = snap.rows, _theme()
    k = kpis(rows)

    st.caption(f"Viewing as **{md_escape(principal.label)}** · simulated now {now:%Y-%m-%d %H:%M} "
               f"({settings.timezone}) · refreshes every {REFRESH_SECONDS} s")
    if snap.paused:
        st.error("⏸ The agent is PAUSED: no emails, reply processing or follow-ups until the Cutover Manager "
                 "resumes it.")
    if not rows:
        st.info("No tasks in your view.")
        return

    tiles = [("Tasks", k["total"]), ("Complete", f"{k['pct_complete']:.0f}%"), ("Ready", k["ready"]),
             ("In progress", k["in_progress"]), ("Blocked", k["blocked"]), ("On hold", k["on_hold"]),
             ("Overdue", k["overdue"]), ("Critical overdue", k["critical_overdue"])]
    for col, (label, value) in zip(st.columns(len(tiles)), tiles, strict=True):
        col.metric(label, value)

    by_phase, by_stream = progress_by(rows, "phase"), progress_by(rows, "stream")
    left, right = st.columns(2)
    for col, title, data, dim in ((left, "Progress by phase", by_phase, "phase"),
                                  (right, "Progress by stream", by_stream, "stream")):
        with col:
            st.subheader(title)
            st.plotly_chart(charts.status_by(data, dim, mode), key=f"chart_{dim}", config={"displayModeBar": False})
            with st.expander("Table view"):
                st.dataframe(pd.DataFrame([{dim.title(): d[dim], **{GROUP_LABEL[g]: d[g] for g in GROUPS},
                                            "Total": d["total"], "% complete": d["pct_complete"]} for d in data]),
                             hide_index=True, width="stretch")

    st.subheader("Completed tasks over time")
    curve = completion_curve(rows)
    st.plotly_chart(charts.completion_curve(curve, now, mode), key="chart_curve", config={"displayModeBar": False})
    st.caption(f"Planned: by planned end ({len(curve['planned'])} tasks with a plan time). "
               f"Actual: by actual end ({len(curve['actual'])} completed with a recorded time).")

    overdue = [r for r in rows if r.overdue]
    st.subheader(f"Overdue ({len(overdue)})")
    if overdue:
        st.plotly_chart(charts.overdue_bars(rows, mode), key="chart_overdue", config={"displayModeBar": False})
        st.caption("★ = critical task. Worst 20 shown; the table lists all.")
        st.dataframe(_table(sorted(overdue, key=lambda r: -r.minutes_late), {
            "Task ID": lambda r: r.task_id, "Task": lambda r: r.name, "Status": lambda r: r.status,
            "Critical": lambda r: "yes" if r.critical else "", "Planned end": lambda r: _fmt(r.planned_end),
            "Minutes late": lambda r: r.minutes_late, "Primary": lambda r: r.primary_email,
            "Follow-up stage": lambda r: r.ladder_stage or "-",
            "Next follow-up": lambda r: f"{r.next_followup} at {_fmt(r.next_followup_at)}" if r.next_followup else "-",
        }), hide_index=True, width="stretch")
    else:
        st.caption("Nothing is overdue.")

    blocked = [r for r in rows if r.group in ("blocked", "on_hold")]
    st.subheader(f"Blocked and on hold ({len(blocked)})")
    if blocked:
        st.dataframe(_table(blocked, {
            "Task ID": lambda r: r.task_id, "Task": lambda r: r.name, "Status": lambda r: r.status,
            "Why": lambda r: r.status_reason or r.last_comment or "-", "Primary": lambda r: r.primary_email,
            "Planned end": lambda r: _fmt(r.planned_end),
        }), hide_index=True, width="stretch")
    else:
        st.caption("Nothing is blocked or on hold.")

    st.subheader("Follow-up ladder (reminders → backup → Cutover Manager)")
    counts = ladder_counts(rows)
    if any(counts.values()):
        st.plotly_chart(charts.ladder_bars(counts, mode), key="chart_ladder", config={"displayModeBar": False})
        st.dataframe(_table([r for r in rows if r.ladder_stage], {
            "Task ID": lambda r: r.task_id, "Task": lambda r: r.name, "Status": lambda r: r.status,
            "Stage": lambda r: r.ladder_stage,
            "Next": lambda r: f"{r.next_followup} at {_fmt(r.next_followup_at)}" if r.next_followup else "-",
        }), hide_index=True, width="stretch")
    else:
        st.caption("No overdue task has entered the follow-up ladder.")


render()
