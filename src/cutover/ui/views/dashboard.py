"""Dashboard (FR-13): read-only cutover progress, refreshed every 30 seconds.

Uses the same snapshot as the chatbot (engine.queries) through a read-only database
connection, filtered for the viewer chosen in the sidebar (engine.access). Every
chart has a table view; plan text is shown as plain table cells only.

Layout (Phase 10): KPI tiles and the forecast headline stay visible; every other
section is a collapsed one-line section (ui/layout.py).

Phase 12: "Delay what-if" (Cutover Manager only, engine.whatif): outside the auto-refreshing
fragment so the inputs are not interrupted. Read-only: it writes nothing and sends nothing.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pandas as pd
import streamlit as st
from sqlalchemy.orm import Session

from cutover.clock import SimulatedClock
from cutover.config import get_settings
from cutover.engine.access import Role
from cutover.engine.categories import DESCRIPTION as CATEGORY_DESCRIPTION
from cutover.engine.categories import LABEL as CATEGORY_LABEL
from cutover.engine.categories import ORDER as CATEGORY_ORDER
from cutover.engine.categories import (
    OVERDUE_DESCRIPTION,
    OVERDUE_LABEL,
    PROGRESS_DESCRIPTION,
    PROGRESS_LABEL,
    Category,
)
from cutover.engine.dashboard_email import last_and_next
from cutover.engine.whatif import MAX_DELAY_MIN, WhatIfResult, candidates, load_inputs, run_what_if
from cutover.engine.queries import (
    GROUP_LABEL,
    GROUPS,
    ForecastView,
    TaskRow,
    completion_curve,
    forecast_kpis,
    kpis,
    progress_by,
    snapshot,
)
from cutover.ui import charts
from cutover.ui.common import get_engine, get_readonly_engine, md_escape
from cutover.ui.ladder_panel import render_ladder
from cutover.ui.ladder_view import overdue_options
from cutover.ui.layout import section, tile_row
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


def _chart_or_table(chart_fn, table_fn) -> None:  # noqa: ANN001
    """Chart and its table view as two tabs (an expander cannot hold another expander)."""
    t_chart, t_table = st.tabs(["Chart", "Table"])
    with t_chart:
        chart_fn()
    with t_table:
        table_fn()


def _forecast_headline(fv: ForecastView, rows: list[TaskRow]) -> None:
    """FR-11 headline, always visible: forecast tiles and the one alert that says on plan / slipping."""
    st.subheader("Schedule forecast (FR-11)")
    if not fv.available:
        st.warning("⚠ The cutover end **cannot be forecast**: no task has enough schedule data "
                   f"({fv.cannot_forecast_total} task(s) cannot be forecast). "
                   + ("Set CUTOVER_START, or give root tasks a planned start." if fv.anchor is None else ""))
        return
    at_least = "≥ " if fv.lower_bound else ""
    tiles = [("Planned end", _fmt(fv.planned_end)), ("Forecast end", at_least + _fmt(fv.forecast_end)),
             ("Slip", _slip(fv.slip_min)), ("At risk", forecast_kpis(rows)["at_risk"]),
             ("Cannot forecast", fv.cannot_forecast_total)]
    with tile_row("forecast", long_values=True):  # dates and durations: full text, smaller font
        for label, value in tiles:
            st.metric(label, value)
    if fv.slipping:
        st.error(f"🔴 Forecast cutover end slips by **{_slip(fv.slip_min)}**, at or over the "
                 f"{fv.threshold_min} min threshold (FORECAST_SLIP_THRESHOLD_MIN).")
    elif fv.slip_min and fv.slip_min > 0:
        st.info(f"Forecast slip {_slip(fv.slip_min)} is below the {fv.threshold_min} min threshold.")
    else:
        st.success("✅ Forecast cutover end is on or ahead of plan.")
    if fv.cannot_forecast_total:
        st.warning(f"⚠ Partial forecast: {fv.cannot_forecast_total} task(s) cannot be forecast and are not "
                   "in these numbers (see 'Cannot forecast' below).")


def _forecast_sections(fv: ForecastView, rows: list[TaskRow], now: datetime, mode: str | None) -> None:
    """FR-11 details, collapsed: critical path, cannot forecast, method."""
    if fv.available:
        risky = [r for r in rows if (r.at_risk or r.on_critical_path) and not r.cannot_forecast]
        with section("Critical path", "Tasks that set the forecast end and tasks at risk, planned vs forecast",
                     key="sec_dash_cp", count=len(fv.critical_path), icon=":material/route:"):
            path = " → ".join(p.task_id or "hidden task" for p in fv.critical_path)
            st.markdown(f"**Critical path (to the forecast end):** {md_escape(path) or '-'}")
            if fv.lower_bound:
                st.caption("≥ = lower bound: a blocked / on-hold task (or one with an unknown start) feeds the end; "
                           "every minute it stays open past its planned end moves the forecast.")

            def chart() -> None:
                st.plotly_chart(charts.forecast_dumbbell(rows, now, mode), key="chart_forecast",
                                config={"displayModeBar": False})
                st.caption("◆ = on the critical path. Grey line = slip from planned to forecast finish. "
                           "Planned ends without dates in the plan are derived from CUTOVER_START + durations.")

            def table() -> None:
                st.dataframe(_table(sorted(risky, key=lambda r: (not r.on_critical_path, -(r.slip_min or 0))), {
                    "Task ID": lambda r: r.task_id, "Task": lambda r: r.name, "Status": lambda r: r.status,
                    "Critical path": lambda r: "yes" if r.on_critical_path else "",
                    "At risk": lambda r: "yes" if r.at_risk else "",
                    "Planned end": lambda r: _fmt(r.planned_end) + (" (derived)" if r.planned_end_derived else ""),
                    "Forecast end": lambda r: ("≥ " if r.forecast_lower_bound else "") + _fmt(r.forecast_end),
                    "Slip (min)": lambda r: r.slip_min, "Note": lambda r: r.forecast_note or "",
                }), hide_index=True, width="stretch")

            _chart_or_table(chart, table)
    cannot_rows = [r for r in rows if r.cannot_forecast]
    with section("Cannot forecast", "Tasks without enough schedule data: never guessed, listed with the reason",
                 key="sec_dash_cannot", count=len(cannot_rows), icon=":material/help:"):
        if cannot_rows:
            st.dataframe(_table(cannot_rows, {"Task ID": lambda r: r.task_id, "Task": lambda r: r.name,
                                              "Status": lambda r: r.status, "Why": lambda r: r.cannot_forecast}),
                         hide_index=True, width="stretch")
        else:
            st.caption("Every task in your view can be forecast.")
    with section("Forecast method and assumptions", "How the forecast is computed (critical-path method, no LLM)",
                 key="sec_dash_method", icon=":material/functions:"):
        anchor = _fmt(fv.anchor) if fv.anchor else "not set"
        st.markdown("\n".join(f"- {a}" for a in fv.assumptions)
                    + f"\n- CUTOVER_START: {anchor}; FORECAST_SLIP_THRESHOLD_MIN: {fv.threshold_min} min."
                    + "\n- All numbers are computed by the agent's code (critical-path method), never by the LLM.")


def _status_table(items: list[TaskRow]) -> pd.DataFrame:
    return _table(items, {
        "Task ID": lambda r: r.task_id, "Task": lambda r: r.name, "Status": lambda r: r.status,
        "Why": lambda r: r.category_note or r.status_reason or r.last_comment or "-",
        "Primary": lambda r: r.primary_email, "Planned end": lambda r: _fmt(r.planned_end),
    })


@st.fragment(run_every=REFRESH_SECONDS)
def render() -> None:
    now = clock.now()
    with Session(get_readonly_engine()) as s:
        snap = snapshot(s, principal, now, settings)
    rows, mode = snap.rows, _theme()
    k = kpis(rows)

    st.caption(f"Viewing as **{md_escape(principal.label)}** · simulated now {now:%Y-%m-%d %H:%M} "
               f"({settings.timezone}) · refreshes every {REFRESH_SECONDS} s")
    if not rows:
        st.info("No tasks in your view.")
        return

    # --- always visible: KPI tiles and the forecast headline -----------------------------------
    # Phase 14: the six readiness categories (engine.categories; they add up to Tasks) + the overdue overlay
    tiles = [("Tasks", k["total"], "Every task in your view, Auto summary tasks excluded."),
             (PROGRESS_LABEL, f"{k['pct_complete']:.0f}%", PROGRESS_DESCRIPTION),
             *[(CATEGORY_LABEL[c], k[str(c)], CATEGORY_DESCRIPTION[c]) for c in CATEGORY_ORDER],
             (OVERDUE_LABEL, k["overdue"], OVERDUE_DESCRIPTION),
             ("Critical overdue", k["critical_overdue"], "Overdue and critical (Critical=Y or on the critical path).")]
    with tile_row("kpi"):  # wraps: 2 rows of 5 on a desktop window, more rows when narrower
        for label, value, help_ in tiles:
            st.metric(label, value, help=help_)
    if snap.forecast is not None:
        _forecast_headline(snap.forecast, rows)

    # --- details: one collapsed section each ------------------------------------------------------
    st.subheader("Details")
    if snap.forecast is not None:
        _forecast_sections(snap.forecast, rows, now, mode)

    by_phase, by_stream = progress_by(rows, "phase"), progress_by(rows, "stream")
    with section("Progress by phase and stream", "Share of tasks per status in each cutover phase and stream",
                 key="sec_dash_progress", icon=":material/stacked_bar_chart:"):
        left, right = st.columns(2)
        for col, title, data, dim in ((left, "By phase", by_phase, "phase"),
                                      (right, "By stream", by_stream, "stream")):
            with col:
                st.markdown(f"**{title}**")
                _chart_or_table(
                    lambda data=data, dim=dim: st.plotly_chart(charts.status_by(data, dim, mode), key=f"chart_{dim}",
                                                               config={"displayModeBar": False}),
                    lambda data=data, dim=dim: st.dataframe(pd.DataFrame([
                        {dim.title(): d[dim], **{GROUP_LABEL[g]: d[g] for g in GROUPS}, "Total": d["total"],
                         PROGRESS_LABEL: d["pct_complete"]} for d in data]), hide_index=True, width="stretch"))

    curve = completion_curve(rows)
    with section("Completed tasks over time", "Cumulative completions: planned vs actual, with a 'now' line",
                 key="sec_dash_curve", icon=":material/show_chart:"):
        st.plotly_chart(charts.completion_curve(curve, now, mode), key="chart_curve",
                        config={"displayModeBar": False})
        st.caption(f"Planned: by planned end ({len(curve['planned'])} tasks with a plan time). "
                   f"Actual: by actual end ({len(curve['actual'])} completed with a recorded time).")

    overdue = [r for r in rows if r.overdue]
    with section(OVERDUE_LABEL, OVERDUE_DESCRIPTION + " Worst first, with the follow-up stage.",
                 key="sec_dash_overdue", count=len(overdue), icon=":material/alarm:"):
        if overdue:
            def overdue_chart() -> None:
                st.plotly_chart(charts.overdue_bars(rows, mode), key="chart_overdue",
                                config={"displayModeBar": False})
                st.caption("★ = critical task (Critical=Y in the plan, or on the forecast critical path). "
                           "Worst 20 shown; the table lists all.")

            _chart_or_table(
                overdue_chart,
                lambda: st.dataframe(_table(sorted(overdue, key=lambda r: -r.minutes_late), {
                    "Task ID": lambda r: r.task_id, "Task": lambda r: r.name, "Status": lambda r: r.status,
                    "Critical": lambda r: "yes" if r.critical else "",
                    "Planned end": lambda r: _fmt(r.planned_end) + (" (derived)" if r.planned_end_derived else ""),
                    "Forecast end": lambda r: ("≥ " if r.forecast_lower_bound else "") + _fmt(r.forecast_end),
                    "Minutes late": lambda r: r.minutes_late, "Primary": lambda r: r.primary_email,
                    "Follow-up stage": lambda r: r.ladder_stage or "-",
                    "Next follow-up": lambda r: (f"{r.next_followup} at {_fmt(r.next_followup_at)}"
                                                 if r.next_followup else "-"),
                }), hide_index=True, width="stretch"))
        else:
            st.caption("Nothing is overdue.")

    blocked = [r for r in rows if r.group == Category.BLOCKED and not r.auto_summary]
    with section(CATEGORY_LABEL[Category.BLOCKED], CATEGORY_DESCRIPTION[Category.BLOCKED], key="sec_dash_blocked",
                 count=len(blocked), icon=":material/block:"):
        if blocked:
            st.dataframe(_status_table(blocked), hide_index=True, width="stretch")
        else:
            st.caption("Nothing is blocked.")

    with section("Follow-up ladder", "One overdue task: reminders → backup → Workstream Lead → Cutover Manager "
                 "→ Leadership", key="sec_dash_ladder", count=len(overdue_options(rows)), icon=":material/stairs:"):
        render_ladder(principal, rows, now, settings, paused=snap.paused, key="ladder_task_dash")

    if principal.sees_everything:  # coordinator information
        gaps = snap.forecast.contact_gaps if snap.forecast is not None else []
        with section("Escalation contact warnings", "Escalation levels with nobody to contact in the People sheet",
                     key="sec_dash_gaps", count=len(gaps),
                     icon=":material/warning:" if gaps else ":material/check_circle:"):
            for gap in gaps:
                st.warning(f"⚠ Escalation contact missing: {md_escape(gap)}")
            if not gaps:
                st.caption("Every escalation level has a contact.")
        with section("Dashboard email (FR-13)", "When the digest was last sent and when the next one is due",
                     key="sec_dash_digest", icon=":material/mail:"):
            last, nxt = last_and_next(get_readonly_engine(), settings, now)
            with tile_row("dash_digest", long_values=True):
                st.metric("Last digest (simulated)", _fmt(last.sim_utc.replace(tzinfo=UTC)) if last else "none yet")
                st.metric("Next scheduled (simulated)", _fmt(nxt))
            st.caption(f"Every {settings.dashboard_email_interval_min} min to the Cutover Manager(s) and "
                       "Leadership. The Cutover Manager can send one now on the Status page.")


render()


def _what_if_result(r: WhatIfResult) -> None:
    if r.cannot_forecast:
        st.warning(f"Cannot forecast: {md_escape(r.cannot_forecast)}")
        return
    at_least = "≥ " if r.lower_bound else ""
    with tile_row("whatif", long_values=True):
        st.metric("Predicted end now", at_least + _fmt(r.current_end))
        st.metric(f"With +{r.delay_min} min", at_least + _fmt(r.new_end))
        st.metric("Extra delay on cutover end", f"{r.extra_end_min} min")
        st.metric("On critical path", "yes" if r.on_critical_path else "no")
    if r.extra_end_min == 0:
        st.success(f"Absorbed by slack: the cutover end does not move ({r.absorbed_min} min absorbed).")
    elif r.absorbed_min:
        st.info(f"{r.absorbed_min} min of the delay is absorbed by slack; {r.extra_end_min} min reaches the end.")
    st.markdown(f"**Tasks pushed past their planned end** ({len(r.pushed_late)})")
    if r.pushed_late:
        st.dataframe(pd.DataFrame([{"Task ID": p.task_id, "Task": p.name, "Planned end": _fmt(p.planned_end),
                                    "Forecast end": _fmt(p.forecast_end), "Minutes late": p.late_min}
                                   for p in r.pushed_late]), hide_index=True, width="stretch")
    else:
        st.caption("None: no task that is on time now becomes late.")
    st.markdown("**New critical path**")
    st.caption(" → ".join(r.new_critical_path) or "-")
    if r.partial:
        st.caption(f"Partial: {r.partial} task(s) elsewhere in the plan cannot be forecast and are not included.")


def what_if_section() -> None:
    """Cutover Manager only (checked here AND in engine.whatif before anything is read)."""
    if principal.role != Role.CUTOVER_MANAGER:
        return
    now = clock.now()
    with section("Delay what-if", "If one task finishes later: the effect on the cutover end, slack and "
                 "the critical path (read-only: nothing is saved or sent)", key="sec_dash_whatif",
                 icon=":material/science:"):
        inputs, _ = load_inputs(get_readonly_engine(), settings, now)
        options = dict(candidates(inputs))
        if not options:
            st.caption("No open task to delay.")
            return
        pick = st.selectbox("Task (type to search)", list(options),
                            format_func=lambda tid: f"{tid} · {options[tid]}", key="whatif_task")
        a, b = st.columns([2, 1])
        amount = a.number_input("Delay", min_value=1, max_value=MAX_DELAY_MIN, value=30, step=5, key="whatif_amount")
        unit = b.radio("Unit", ["minutes", "hours"], horizontal=True, key="whatif_unit")
        minutes = int(amount) * (60 if unit == "hours" else 1)
        if st.button("Run", key="whatif_run"):
            if minutes > MAX_DELAY_MIN:
                st.error(f"At most {MAX_DELAY_MIN // 60} hours.")
            else:
                st.session_state["whatif_result"] = run_what_if(principal, get_readonly_engine(), settings, now,
                                                                pick, minutes)
        result = st.session_state.get("whatif_result")
        if isinstance(result, WhatIfResult):
            st.caption(f"Result for {result.task_id} · {result.name}, +{result.delay_min} min "
                       f"(simulated now {_fmt(now)})")
            _what_if_result(result)


what_if_section()
