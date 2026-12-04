"""Readiness page (FR-02): what may start now, what waits and why, what is overdue.

Includes the Cutover Manager controls (FR-09): time travel (SimulatedClock),
global pause and status override, plus the FR-05/FR-04 follow-up ladder of
overdue tasks with a "Run follow-ups now" button. Every control writes an audit
event. Emails are sent only by the agent rules (mock mail in the PoC).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pandas as pd
import streamlit as st
from sqlalchemy.orm import Session

from cutover.adapters.mail_factory import make_mail_provider
from cutover.adapters.plan_excel import ExcelPlanSource
from cutover.clock import SimulatedClock
from cutover.config import get_settings
from cutover.db import is_paused, record_event, set_paused, to_naive_utc
from cutover.engine.readiness import ReadinessResult, TaskView, evaluate
from cutover.engine.status import ALL_STATUSES, COMPLETED, is_status
from cutover.engine import followups
from cutover.engine.task_repo import load_task_views, override_status
from cutover.engine.access import visible_task_ids
from cutover.engine.queries import last_notifications, snapshot, task_table
from cutover.ui.common import get_engine, get_readonly_engine
from cutover.ui.guard import actor, can_write, locked_note
from cutover.ui.viewer import viewer_sidebar

settings = get_settings()
engine = get_engine()
tz = settings.tz
clock = SimulatedClock(engine, tz)

st.title("Readiness")
principal = viewer_sidebar()
if principal is None:
    st.info("Pick a valid viewer in the sidebar.")
    st.stop()
WRITE = can_write(principal)  # Phase 9: Cutover Manager + admin password for every control below
ACTOR = actor(principal)
header = st.container()  # filled at the end, after any control changed the state


def _fmt(dt: datetime | None) -> str:
    return dt.astimezone(tz).strftime("%Y-%m-%d %H:%M") if dt else ""


def _flash(kind: str, msg: str) -> None:
    """Show msg after a rerun. WHY rerun: widgets drawn above the action (e.g. the
    Pause/Resume label) would otherwise show the old state until the next click."""
    st.session_state["readiness_flash"] = (kind, msg)
    st.rerun()


def _clock_event(event_type: str, before, after, reason: str) -> None:
    with Session(engine) as s, s.begin():
        record_event(s, actor=ACTOR, event_type=event_type, sim_utc=to_naive_utc(clock.now()),
                     entity_type="control", entity_id="clock",
                     before={"offset_seconds": before.total_seconds()},
                     after={"offset_seconds": after.total_seconds()}, reason=reason)


def _advance(delta: timedelta, reason: str) -> None:
    before = clock.offset()
    after = clock.advance(delta)
    _clock_event("clock_advanced", before, after, reason)
    _flash("info", f"Simulated time moved forward by {delta}.")


# --- time travel --------------------------------------------------------------

if WRITE:
    with st.expander("Time travel (simulated clock)", expanded=True):
        st.caption("Moves the agent's clock forward only. Real email sending stays blocked while the offset is not zero.")
        b1, b2, b3, b4 = st.columns(4)
        if b1.button("+15 min"):
            _advance(timedelta(minutes=15), "+15 min")
        if b2.button("+1 hour"):
            _advance(timedelta(hours=1), "+1 hour")
        if b3.button("+1 day"):
            _advance(timedelta(days=1), "+1 day")
        if b4.button("Reset to real time"):
            before = clock.offset()
            _clock_event("clock_reset", before, clock.reset(), "reset to real time")
            _flash("info", "Clock reset to real time.")

        now_local = clock.now()
        j1, j2, j3 = st.columns([2, 2, 1])
        jump_date = j1.date_input("Jump to date", value=now_local.date())
        jump_time = j2.time_input("Jump to time", value=now_local.time().replace(second=0, microsecond=0),
                                  step=timedelta(minutes=15))
        if j3.button("Jump"):
            target = datetime.combine(jump_date, jump_time, tzinfo=tz)
            delta = target - clock.now()
            if delta < timedelta(0):
                _flash("warning", "That time is in the simulated past. Reset to real time first, then jump.")
            else:
                _advance(delta, f"jump to {target.isoformat()}")
else:
    locked_note("Time travel")

# --- pause --------------------------------------------------------------------

with Session(engine) as s:
    paused = is_paused(s)

if WRITE:
    with st.expander("Global pause", expanded=paused):
        st.caption("While paused, no task is READY (listed as 'held by pause'), no reply is processed and no "
                   "follow-up is sent. After Resume, each overdue task gets only its next follow-up step.")
        p1, p2 = st.columns([4, 1])
        pause_reason = p1.text_input("Reason (required)", key="pause_reason")
        if p2.button("Resume agent" if paused else "Pause agent", type="primary" if not paused else "secondary"):
            try:
                with Session(engine) as s, s.begin():
                    set_paused(s, not paused, actor=ACTOR, reason=pause_reason, sim_utc=to_naive_utc(clock.now()))
                _flash("info", "Resumed." if paused else "Agent paused.")
            except ValueError as exc:
                _flash("warning", str(exc))
else:
    locked_note("Pause / resume")

# --- status override ------------------------------------------------------------

with Session(engine) as s:
    task_views = load_task_views(s, tz)

if WRITE:
    with st.expander("Status override (Cutover Manager)"):
        if not task_views:
            st.info("No tasks. Import the plan on the Plan & Validation page.")
        else:
            with st.form("override", clear_on_submit=True):
                o1, o2 = st.columns([3, 2])
                pick = o1.selectbox("Task", list(task_views),
                                    format_func=lambda i: f"{i} — {task_views[i].name} [{task_views[i].status}]")
                new_status = o2.selectbox("New status", ALL_STATUSES)
                reason = st.text_input("Reason (required)")
                if st.form_submit_button("Save status"):
                    try:
                        rel, plan_err = override_status(engine, ExcelPlanSource(settings.plan_path), pick, new_status,
                                                        reason, actor=ACTOR, clock=clock)
                        released = [t.task_id for t in rel.ready + rel.unassigned_ready]
                        msg = f"{pick} set to {new_status}. Follow-ups restart from reminder 1 if it is still overdue."
                        if released:
                            msg += " Released successors (emailed on the agent's next tick): " + ", ".join(released)
                        if plan_err:
                            _flash("warning", msg + f" Plan file NOT updated: {plan_err}")
                        _flash("success", msg)
                    except (ValueError, KeyError) as exc:
                        _flash("warning", f"Not saved: {exc}")
else:
    locked_note("Status override")

# --- evaluation -----------------------------------------------------------------

now = clock.now()
result: ReadinessResult = evaluate(task_views, now, paused)  # all tasks: predecessors may be outside the view
with Session(engine) as s:
    visible = visible_task_ids(s, principal)
result = ReadinessResult(**{f: [x for x in getattr(result, f) if x.task_id in visible]
                            for f in ("ready", "unassigned_ready", "held_by_pause", "waiting", "overdue")})

with header:
    offset = clock.offset()
    c1, c2, c3 = st.columns(3)
    c1.metric("Simulated now", now.strftime("%Y-%m-%d %H:%M"), help=settings.timezone)
    c2.metric("Clock offset", f"+{offset}" if offset else "0 (real time)")
    c3.metric("Global pause", "ON" if paused else "off")
    if paused:
        st.error("Global pause is ON: no task is ready and no outbound action will be taken.")
    if "readiness_flash" in st.session_state:
        kind, msg = st.session_state.pop("readiness_flash")
        getattr(st, kind)(msg)

m = st.columns(5)
for col, (label, items) in zip(m, [
    ("Ready", result.ready), ("Unassigned ready", result.unassigned_ready),
    ("Held by pause", result.held_by_pause), ("Waiting", result.waiting), ("Overdue", result.overdue),
], strict=True):
    col.metric(label, len(items))


def _task_df(items: list[TaskView]) -> pd.DataFrame:
    return pd.DataFrame([{"Task ID": t.task_id, "Task Name": t.name, "Primary Email": t.primary_email,
                          "Planned start": _fmt(t.planned_start), "Planned end": _fmt(t.planned_end)}
                         for t in items])


t_all, *tabs = st.tabs(["All tasks", "Ready", "Unassigned ready", "Held by pause", "Waiting", "Overdue",
                        "Follow-ups"])
with t_all:
    st.caption("Every task you may see, with its status and follow-up timing (simulated time, "
               f"{settings.timezone}). Read-only.")
    with Session(get_readonly_engine()) as s:
        all_rows = snapshot(s, principal, now, settings).rows  # role-scoped (engine.access)
        last_sent = last_notifications(s, [r.task_id for r in all_rows])
    f1, f2 = st.columns(2)
    status_filter = f1.multiselect("Status", sorted({r.status for r in all_rows}), key="all_status")
    stream_filter = f2.multiselect("Stream", sorted({r.stream or "" for r in all_rows}), key="all_stream")
    table = task_table(all_rows, last_sent, tz, statuses=status_filter, streams=stream_filter)
    st.caption(f"{len(table)} of {len(all_rows)} tasks")
    st.dataframe(pd.DataFrame(table), hide_index=True, width="stretch")
with tabs[0]:
    st.caption("Emailed by the agent on its next tick (FR-03), subject to pause and ALLOWLIST_EMAILS.")
    st.dataframe(_task_df(result.ready), hide_index=True, width="stretch")
with tabs[1]:
    st.caption("Could start, but have no primary email. The Cutover Manager must assign someone.")
    st.dataframe(_task_df(result.unassigned_ready), hide_index=True, width="stretch")
with tabs[2]:
    st.dataframe(_task_df(result.held_by_pause), hide_index=True, width="stretch")
with tabs[3]:
    st.dataframe(pd.DataFrame([{
        "Task ID": w.task_id, "Task Name": w.name,
        "Blocking predecessors": ", ".join(f"{b.task_id} ({b.status or 'not in plan'})" if b.task_id in visible
                                           else "hidden task" for b in w.blockers),
        "Starts at": _fmt(w.starts_at), "Why waiting": "; ".join(w.reasons),
    } for w in result.waiting]), hide_index=True, width="stretch")
with tabs[4]:
    st.dataframe(pd.DataFrame([{
        "Task ID": o.task_id, "Task Name": o.name, "Status": o.status, "Planned end": _fmt(o.planned_end),
        "Minutes late": o.minutes_late,
    } for o in result.overdue]), hide_index=True, width="stretch")

with tabs[5]:
    st.caption(f"Overdue tasks get reminder 1 at planned end + {settings.no_response_minutes} min, then every "
               f"{settings.reminder_interval_min} min up to {settings.max_reminders} reminders, then the backup, "
               f"then the Workstream Lead, the Cutover Manager and Leadership, one level every "
               f"{settings.escalation_step_min} min (a level with nobody to contact is recorded as no_contact and "
               "the next level follows at once). One step per task per run; an assignee reply delays the next "
               "step. Times are simulated. Tasks without a planned end use the end derived from CUTOVER_START.")
    if not WRITE:
        locked_note("Run follow-ups now")
    elif st.button("Run follow-ups now", key="run_followups"):
        try:
            fr = followups.run_now(engine, make_mail_provider(settings, engine, clock), settings, clock, actor=ACTOR)
        except ValueError as exc:
            _flash("warning", f"Follow-ups not run: {exc}")
        if fr.paused:
            _flash("warning", "Global pause is on: no follow-ups were sent.")
        fired = ", ".join(f"{t} {st_} {n} ({o})" for t, st_, n, o in fr.fired) or "nothing due"
        _flash("success", f"Follow-ups: {fired}")
    with Session(engine) as s:
        all_facts = followups.load_facts(s, tz, settings=settings)
    rows = []
    for tid, f in all_facts.items():
        if tid not in visible:
            continue
        why = followups.ineligible_reason(f)
        late = int((now - f.planned_end).total_seconds() // 60) if f.planned_end and now > f.planned_end else 0
        if not f.done and not (late and not is_status(f.status, COMPLETED)):
            continue  # not overdue and never followed up: nothing to show
        ladder = followups.projected_ladder(f, settings)
        done = "; ".join(f"{i.step} {i.number} {i.outcome} {_fmt(i.when)}" for i in ladder if i.state == "done")
        nxt = next((i for i in ladder if i.state == "next"), None)
        if why is not None:
            next_txt = f"not eligible: {why}"
        elif nxt is None:
            next_txt = "ladder finished (no more follow-ups this episode)"
        else:
            next_txt = f"{nxt.step} {nxt.number} at {_fmt(nxt.when)}" + (" (due now)" if nxt.when <= now else "")
        planned = _fmt(f.planned_end) + (" (derived)" if f.planned_end_derived else "")
        rows.append({"Task ID": tid, "Task Name": f.name, "Status": f.status, "Planned end": planned,
                     "Minutes late": late, "Episode": f.episode, "Steps done": done or "-", "Next": next_txt})
    if rows:
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
    else:
        st.caption("No overdue tasks.")

st.caption(f"Evaluated at {now.astimezone(UTC):%Y-%m-%d %H:%M} UTC · {len(task_views)} tasks")
