"""Test lab (Phase 11): reset a rehearsal, reload the plan, set the cutover start time.

Cutover Manager only (viewer.require_role; Phase 10: that viewer itself needs the admin password).
Every action needs the unlocked Cutover Manager (ui.guard.can_write) AND a typed confirmation word, and it only ENQUEUES a control request: the agent
executes it under its lease and re-checks every rule itself (engine.control_requests, test_lab).
This page never writes to the plan or the runtime tables. When the agent is not running, a
request waits, and the page says so.

Safe by default: Reset, uploading a plan, resetting statuses and shifting planned dates are
offered only in test mode (mock mail and chat, DRY_RUN=true) - with no override here.
Delete old tests lives on the Simulated Inbox / Teams pages, next to the data it deletes.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pandas as pd
import streamlit as st
from sqlalchemy.orm import Session

from cutover.clock import SimulatedClock
from cutover.db import TestCycle, current_cycle_id
from cutover.engine.plan_location import refuse_if_sharepoint
from cutover.engine import control_requests as cr
from cutover.engine.access import Role
from cutover.engine.cutover_start import effective_cutover_start
from cutover.engine.test_lab import (
    KEEP,
    MAX_START_MINUTES,
    RELOAD_CONFIRM,
    RESET,
    RESET_CONFIRM,
    START_CONFIRM,
    reset_refusal,
    shift_preview,
    validate_upload,
)
from cutover.engine.plan_store import latest_import, report_of
from cutover.ui.common import get_engine, local, runtime_settings
from cutover.ui.guard import actor, can_write, locked_note
from cutover.ui.plan_report import render_report
from cutover.ui.viewer import require_role, viewer_sidebar

LABELS = {cr.RESET_TEST: "Reset test", cr.RELOAD_PLAN: "Reload plan data", cr.SET_CUTOVER_START: "Cutover start time",
          cr.DELETE_OLD_CYCLES: "Delete old tests"}
CURRENT, UPLOAD = "Current file", "Upload a new .xlsx"
KEEP_LABEL, RESET_LABEL = "Keep statuses", "Reset statuses (new test cycle)"
AT, NOW_PLUS, CLEAR = "Date and time", "Now + N minutes", "Clear (use CUTOVER_START)"

settings = runtime_settings()
engine = get_engine()
clock = SimulatedClock(engine, settings.tz)
TZ = settings.timezone

st.title("Test lab")
principal = require_role(viewer_sidebar(), Role.CUTOVER_MANAGER, page="Test lab")  # Phase 10 page gate
WRITE = can_write(principal)
ACTOR = actor(principal)
if "lab_flash" in st.session_state:
    kind, msg = st.session_state.pop("lab_flash")
    getattr(st, kind)(msg)


def _flash(kind: str, msg: str) -> None:
    st.session_state["lab_flash"] = (kind, msg)
    st.rerun()


def _fmt(dt: datetime | None) -> str:
    return dt.astimezone(settings.tz).strftime("%Y-%m-%d %H:%M") if dt is not None else "not set"


def _fmt_delta(delta: timedelta) -> str:
    minutes = int(delta.total_seconds() // 60)
    sign, minutes = ("-" if minutes < 0 else "+"), abs(minutes)
    days, rest = divmod(minutes, 24 * 60)
    hours, mins = divmod(rest, 60)
    parts = []
    if days:
        parts.append(f"{days} d")
    if hours:
        parts.append(f"{hours} h")
    if mins or not parts:
        parts.append(f"{mins} min")
    return sign + " ".join(parts)


def _confirm(word: str, key: str) -> bool:
    return st.text_input(f"Type {word} to confirm", key=key) == word


RUNNING = cr.agent_running(engine)


def _submit(kind: str, params: dict, payload: bytes | None = None, name: str | None = None) -> None:
    """Enqueue only; the agent executes. Never call engine write functions from here."""
    try:
        rid = cr.enqueue(engine, kind=kind, params=params, requested_by=ACTOR, clock=clock,
                         payload=payload, payload_name=name)
    except ValueError as exc:
        _flash("warning", f"Not queued: {exc}")
    _flash("success", f"Request #{rid} ({LABELS[kind]}) queued. "
           + ("The agent runs it within one poll interval." if RUNNING
              else "Waiting for the agent: it is not running (docker compose start agent)."))


# --- status -------------------------------------------------------------------------------------

with Session(engine) as s:
    cycle_id = current_cycle_id(s)
    cycle = s.get(TestCycle, cycle_id)
    started = cycle.started_real_utc if cycle else None
TEST_MODE_REFUSAL = reset_refusal(settings)
st.caption(f"MAIL_PROVIDER={settings.mail_provider} · CHAT_PROVIDER={settings.chat_provider} · "
           f"DRY_RUN={str(settings.dry_run).lower()} · test in progress: cycle {cycle_id}, started "
           f"{local(started)} ({TZ})")
if RUNNING:
    st.success(f"Agent running: it executes queued requests within {settings.poll_interval_seconds}s.")
else:
    st.warning("Agent not running: requests wait for the agent. Start it with `docker compose start agent`.")

st.subheader("Requests")
views = cr.request_views(engine, limit=10)
if views:
    def _state(v: cr.RequestView) -> str:
        if v.state != cr.PENDING:
            return v.state
        return "pending: queued" if RUNNING else "pending: waiting for the agent"

    st.dataframe(pd.DataFrame([{
        "#": v.id, "Action": LABELS.get(v.kind, v.kind), "State": _state(v), "Requested by": v.requested_by,
        "Requested": local(v.requested_real_utc, "%Y-%m-%d %H:%M:%S"),
        "Finished": local(v.finished_real_utc, "%Y-%m-%d %H:%M:%S"),
        "Result": "; ".join(f"{k}: {val}" for k, val in v.result.items()),
    } for v in views]), hide_index=True, width="stretch")  # dataframe cells are plain text
else:
    st.caption("No requests yet.")
st.button("Refresh", key="lab_refresh")

# --- a. Reset test -----------------------------------------------------------------------------------

st.subheader("Reset test")
st.caption("Backs up the database and the plan Excel (backups folder next to the database), then starts a new "
           "test cycle: the current one is kept as an old test, every task goes back to Not Started in the "
           "database and the plan Excel (planned dates kept), and the clock offset returns to 0. People, the "
           "plan and all audit events are kept. Only with mock mail and chat and DRY_RUN=true.")
if TEST_MODE_REFUSAL:
    st.warning(f"Reset is not available: {TEST_MODE_REFUSAL}")
elif not WRITE:
    locked_note("Reset test")
else:
    ok = _confirm(RESET_CONFIRM, "lab_reset_confirm")
    if st.button("Request reset", key="lab_reset", disabled=not ok):
        _submit(cr.RESET_TEST, {"confirm": RESET_CONFIRM})

# --- b. Reload plan data -------------------------------------------------------------------------------

st.subheader("Reload plan data")
st.caption("Re-imports the plan Excel now (the agent also re-imports it when the file changes). Upload a new "
           ".xlsx to replace the plan: it is validated first and the old file is backed up. Keep statuses: the "
           "database keeps task progress. Reset statuses: also starts a new test cycle (as Reset test).")
if not WRITE:
    locked_note("Reload plan data")
else:
    source = st.radio("Plan source", [CURRENT, UPLOAD] if not TEST_MODE_REFUSAL else [CURRENT],
                      key="lab_reload_source", horizontal=True)
    upload: tuple[str, bytes] | None = None
    ready = True
    if source == UPLOAD:
        f = st.file_uploader("Plan workbook (.xlsx)", type=["xlsx"], key="lab_upload")
        ready = False
        if f is not None:
            data = f.getvalue()
            try:
                report = validate_upload(f.name, data, settings)
            except ValueError as exc:
                st.error(f"Not accepted: {exc}")
            except Exception as exc:  # noqa: BLE001 - unreadable workbook: show it, don't crash
                st.error(f"Could not read the file ({type(exc).__name__}).")
            else:
                st.markdown("**Validation report** (nothing saved yet)")
                render_report(report, "lab")
                ready = report.ok
                upload = (f.name, data)
    statuses = st.radio("Statuses", [KEEP_LABEL, RESET_LABEL] if not TEST_MODE_REFUSAL else [KEEP_LABEL],
                        key="lab_reload_statuses", horizontal=True)
    if TEST_MODE_REFUSAL:
        st.caption(f"Uploading a plan and resetting statuses are test-mode only: {TEST_MODE_REFUSAL}")
    ok = _confirm(RELOAD_CONFIRM, "lab_reload_confirm")
    sp_refusal = refuse_if_sharepoint(settings)  # v0.26: a controlled SharePoint plan is never reloaded here
    if sp_refusal:
        st.caption(sp_refusal)
    if st.button("Request reload", key="lab_reload", disabled=not (ok and ready) or bool(sp_refusal)):
        _submit(cr.RELOAD_PLAN, {"confirm": RELOAD_CONFIRM, "source": "upload" if upload else "current",
                                 "statuses": RESET if statuses == RESET_LABEL else KEEP},
                payload=upload[1] if upload else None, name=upload[0] if upload else None)

with Session(engine) as s:  # Phase 12: the reload's own report, incl. the summary-task errors/warnings
    last_import = latest_import(s)
if last_import is not None:  # a subheader, not a section: render_report has its own sections (no nesting)
    st.markdown("**Latest import report**")
    st.caption(f"#{last_import.id} · {local(last_import.real_utc, '%Y-%m-%d %H:%M:%S')} · source "
               f"{last_import.source} · by {last_import.actor}")
    render_report(report_of(last_import), "lab_last")

# --- c. Cutover start time -----------------------------------------------------------------------------

st.subheader("Cutover start time")
with Session(engine) as s:
    effective, source_label = effective_cutover_start(s, settings)
st.markdown(f"**Effective:** {_fmt(effective)} ({TZ}) · **source:** {source_label}")
st.caption("Anchors the forecast, derived planned ends and overdue detection. No task is released or emailed "
           "before it (RELEASE_GATE_CUTOVER_START). A Test lab value overrides CUTOVER_START until it is cleared.")
if not WRITE:
    locked_note("Cutover start time")
else:
    now = clock.now()
    mode = st.radio("Set", [AT, NOW_PLUS, CLEAR], key="lab_start_mode", horizontal=True)
    if mode == AT:
        default = effective or now
        c1, c2 = st.columns(2)
        day = c1.date_input(f"Date ({TZ})", value=default.date(), key="lab_start_date")
        tod = c2.time_input(f"Time ({TZ})", value=default.time().replace(second=0, microsecond=0),
                            key="lab_start_time", step=60)
        new = datetime.combine(day, tod, tzinfo=settings.tz)
        params: dict = {"mode": "at", "at": new.isoformat()}
    elif mode == NOW_PLUS:
        minutes = int(st.number_input(f"Minutes after the simulated now ({_fmt(now)} {TZ})", min_value=0,
                                      max_value=MAX_START_MINUTES, value=10, step=5, key="lab_start_minutes"))
        new = now + timedelta(minutes=minutes)
        params = {"mode": "now_plus", "minutes": minutes}
        st.caption(f"About {_fmt(new)} ({TZ}); the agent computes it from its own clock when it runs the request.")
    else:
        new = settings.cutover_start_at
        params = {"mode": "clear"}
        st.caption(f"Back to CUTOVER_START: {_fmt(new)} ({TZ}).")

    with Session(engine) as s:
        pv = shift_preview(s, settings, new)
    why_not = pv.why_not or (f"test-mode only: {TEST_MODE_REFUSAL}" if TEST_MODE_REFUSAL else None)
    shift = st.checkbox("Shift all planned dates in the plan by the same change", value=False, key="lab_shift",
                        disabled=why_not is not None,
                        help="Off by default. Moves the Start/End date and time cells of every task in the plan "
                             "Excel (backed up first), then re-imports it.")
    if why_not:
        st.caption(f"Shifting planned dates is not available: {why_not}")
    elif shift:
        st.info(f"Preview: {pv.dated_tasks} task(s) with planned dates will move by {_fmt_delta(pv.delta)}. "
                "The plan Excel is backed up first.")
        params |= {"shift_dates": True,
                   "preview": {"delta_seconds": int(pv.delta.total_seconds()), "tasks": pv.dated_tasks}}
    ok = _confirm(START_CONFIRM, "lab_start_confirm")
    if st.button("Request cutover start change", key="lab_start", disabled=not ok):
        _submit(cr.SET_CUTOVER_START, {"confirm": START_CONFIRM, **params})
