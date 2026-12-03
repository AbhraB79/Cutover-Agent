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
from cutover.engine.queries import (
    GROUP_LABEL,
    GROUPS,
    ForecastView,
    TaskRow,
    completion_curve,
    forecast_kpis,
    kpis,
    ladder_counts,
    progress_by,
    snapshot,
)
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


def _slip(minutes: int | None) -> str:
    if minutes is None:
        return "-"
    sign = "+" if minutes > 0 else "-" if minutes < 0 else ""
    hours, mins = divmod(abs(minutes), 60)
    return f"{sign}{hours} h {mins} min" if hours else f"{sign}{mins} min"


def _forecast_section(fv: ForecastView, rows: list[TaskRow], now: datetime, mode: str | None) -> None:
    """FR-11: predicted cutover end vs plan, critical path, tasks at risk, and what cannot be forecast."""
    st.subheader("Schedule forecast (FR-11)")
    fk = forecast_kpis(rows)
    cannot_rows = [r for r in rows if r.cannot_forecast]
    if not fv.available:
        st.warning("⚠ The cutover end **cannot be forecast**: no task has enough schedule data "
                   f"({fv.cannot_forecast_total} task(s) cannot be forecast). "
                   + ("Set CUTOVER_START, or give root tasks a planned start." if fv.anchor is None else ""))
    else:
        at_least = "≥ " if fv.lower_bound else ""
        tiles = [("Planned end", _fmt(fv.planned_end)), ("Forecast end", at_least + _fmt(fv.forecast_end)),
                 ("Slip", _slip(fv.slip_min)), ("At risk", fk["at_risk"]),
                 ("Cannot forecast", fv.cannot_forecast_total)]
        for col, (label, value) in zip(st.columns(len(tiles)), tiles, strict=True):
            col.metric(label, value)
        if fv.slipping:
            st.error(f"🔴 Forecast cutover end slips by **{_slip(fv.slip_min)}**, at or over the "
                     f"{fv.threshold_min} min threshold (FORECAST_SLIP_THRESHOLD_MIN).")
        elif fv.slip_min and fv.slip_min > 0:
            st.info(f"Forecast slip {_slip(fv.slip_min)} is below the {fv.threshold_min} min threshold.")
        else:
            st.success("✅ Forecast cutover end is on or ahead of plan.")
        if fv.lower_bound:
            st.caption("≥ = lower bound: a blocked / on-hold task (or one with an unknown start) feeds the end; "
                       "every minute it stays open past its planned end moves the forecast.")
        if fv.cannot_forecast_total:
            st.warning(f"⚠ Partial forecast: {fv.cannot_forecast_total} task(s) cannot be forecast and are not "
                       "in these numbers (see the table below).")
        path = " → ".join(p.task_id or "hidden task" for p in fv.critical_path)
        st.markdown(f"**Critical path (to the forecast end):** {md_escape(path) or '-'}")
        st.plotly_chart(charts.forecast_dumbbell(rows, now, mode), key="chart_forecast",
                        config={"displayModeBar": False})
        st.caption("◆ = on the critical path. Grey line = slip from planned to forecast finish. "
                   "Planned ends without dates in the plan are derived from CUTOVER_START + durations.")
        risky = [r for r in rows if (r.at_risk or r.on_critical_path) and not r.cannot_forecast]
        with st.expander(f"Table view: critical path and at-risk tasks ({len(risky)})"):
            st.dataframe(_table(sorted(risky, key=lambda r: (not r.on_critical_path, -(r.slip_min or 0))), {
                "Task ID": lambda r: r.task_id, "Task": lambda r: r.name, "Status": lambda r: r.status,
                "Critical path": lambda r: "yes" if r.on_critical_path else "",
                "At risk": lambda r: "yes" if r.at_risk else "",
                "Planned end": lambda r: _fmt(r.planned_end) + (" (derived)" if r.planned_end_derived else ""),
                "Forecast end": lambda r: ("≥ " if r.forecast_lower_bound else "") + _fmt(r.forecast_end),
                "Slip (min)": lambda r: r.slip_min, "Note": lambda r: r.forecast_note or "",
            }), hide_index=True, width="stretch")
    if cannot_rows:
        with st.expander(f"Cannot forecast ({len(cannot_rows)} in your view) - never guessed", expanded=not fv.available):
            st.dataframe(_table(cannot_rows, {"Task ID": lambda r: r.task_id, "Task": lambda r: r.name,
                                              "Status": lambda r: r.status, "Why": lambda r: r.cannot_forecast}),
                         hide_index=True, width="stretch")
    for gap in fv.contact_gaps:
        st.warning(f"⚠ Escalation contact missing: {md_escape(gap)}")
    with st.expander("Forecast method and assumptions"):
        anchor = _fmt(fv.anchor) if fv.anchor else "not set"
        st.markdown("\n".join(f"- {a}" for a in fv.assumptions)
                    + f"\n- CUTOVER_START: {anchor}; FORECAST_SLIP_THRESHOLD_MIN: {fv.threshold_min} min."
                    + "\n- All numbers are computed by the agent's code (critical-path method), never by the LLM.")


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

    if snap.forecast is not None:
        _forecast_section(snap.forecast, rows, now, mode)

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
        st.caption("★ = critical task (Critical=Y in the plan, or on the forecast critical path). "
                   "Worst 20 shown; the table lists all.")
        st.dataframe(_table(sorted(overdue, key=lambda r: -r.minutes_late), {
            "Task ID": lambda r: r.task_id, "Task": lambda r: r.name, "Status": lambda r: r.status,
            "Critical": lambda r: "yes" if r.critical else "",
            "Planned end": lambda r: _fmt(r.planned_end) + (" (derived)" if r.planned_end_derived else ""),
            "Forecast end": lambda r: ("≥ " if r.forecast_lower_bound else "") + _fmt(r.forecast_end),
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

    st.subheader("Follow-up ladder (reminders → backup → Workstream Lead → Cutover Manager → Leadership)")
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
