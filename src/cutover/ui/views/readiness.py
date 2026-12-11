"""Readiness page (FR-02): every task in exactly one readiness category (Phase 14, engine.categories).

Tiles and tabs, in order: Ready - Notified, Waiting, Blocked, Unassigned ready, Held by pause,
Completed (they add up to the plan total minus Auto summary tasks), then Overdue (an overlay, with
the follow-up ladder) and Summary tasks (Cutover Manager and Leadership). A search box above the
tabs filters every tab. Classification only: what the agent emails is still decided by
engine.readiness.evaluate().

Includes the Cutover Manager controls (FR-09): time travel (SimulatedClock),
global pause and status override, plus the FR-05/FR-04 follow-up ladder of
overdue tasks with a "Run follow-ups now" button. Every control writes an audit
event. Emails are sent only by the agent rules (mock mail in the PoC).

Layout (Phase 10): the header tiles stay visible; each control panel and each tab's
content is a collapsed section (ui/layout.py).
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pandas as pd
import streamlit as st
from sqlalchemy.orm import Session

from cutover.adapters.mail_factory import make_mail_provider
from cutover.clock import SimulatedClock
from cutover.db import is_paused, record_event, set_paused, to_naive_utc
from cutover.engine.plan_location import plan_writer  # v0.26: None under SharePoint
from cutover.engine import followups
from cutover.engine.categories import DESCRIPTION as CATEGORY_DESCRIPTION
from cutover.engine.categories import LABEL as CATEGORY_LABEL
from cutover.engine.categories import ORDER as CATEGORY_ORDER
from cutover.engine.categories import (
    OVERDUE_DESCRIPTION,
    OVERDUE_LABEL,
    STATUS_DESCRIPTION,
    SUMMARY_DESCRIPTION,
    SUMMARY_LABEL,
    Category,
)
from cutover.engine.queries import awaiting_review, kpis, last_notifications, snapshot, summary_label, work_rows
from cutover.engine.status import ALL_STATUSES
from cutover.engine.task_repo import load_task_views, override_status
from cutover.ui.common import get_engine, get_readonly_engine, runtime_settings
from cutover.ui.guard import actor, can_write, locked_note
from cutover.ui.ladder_panel import render_ladder
from cutover.ui.ladder_view import overdue_options
from cutover.ui.layout import section, tile_row
from cutover.ui.task_groups import matches
from cutover.ui.viewer import viewer_sidebar

settings = runtime_settings()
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
    with section("Time travel", "Move the simulated clock forward (real email stays blocked while offset ≠ 0)",
                 key="sec_ready_clock", icon=":material/update:"):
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
    with section("Global pause", "Stop all outbound actions, or resume them; a reason is required",
                 key="sec_ready_pause", icon=":material/pause_circle:"):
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
    task_views = load_task_views(s, tz, settings)

if WRITE:
    with section("Status override", "Set any task's status by hand (Cutover Manager); a reason is required",
                 key="sec_ready_override", icon=":material/edit_note:"):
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
                        rel, plan_err = override_status(engine, plan_writer(settings), pick, new_status,
                                                        reason, actor=ACTOR, clock=clock, settings=settings)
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

# --- evaluation: the readiness categories (engine.categories via engine.queries.snapshot) --------------

now = clock.now()
with Session(get_readonly_engine()) as s:
    all_rows = snapshot(s, principal, now, settings).rows  # role-scoped (engine.access), classified
    last_sent = last_notifications(s, [r.task_id for r in all_rows])
rows = work_rows(all_rows)  # every category tab; Auto summary tasks have their own tab
summaries = [r for r in all_rows if r.auto_summary]

with header:
    offset = clock.offset()
    with tile_row("ready_header", long_values=True):
        st.metric("Simulated now", now.strftime("%Y-%m-%d %H:%M"), help=settings.timezone)
        st.metric("Clock offset", f"+{offset}" if offset else "0 (real time)")
        st.metric("Global pause", "ON" if paused else "off")
    if paused:
        st.error("Global pause is ON: no task is emailed (ready tasks are 'Held by pause') and no outbound action "
                 "is taken.")
    held_for_review = awaiting_review(rows)  # feat-review-gate: the same count as the chat and the forecast card
    if held_for_review:
        st.caption(f"{held_for_review} tasks awaiting review: held under Waiting until their Reviewed value is Yes "
                   "in the plan (re-import to release them).")
    if "readiness_flash" in st.session_state:
        kind, msg = st.session_state.pop("readiness_flash")
        getattr(st, kind)(msg)

# tiles: the six categories (each task in exactly one; they add up to the plan total minus Auto summary
# tasks) and the Overdue overlay
k = kpis(rows)
with tile_row("ready_kpi"):
    for c in CATEGORY_ORDER:
        st.metric(CATEGORY_LABEL[c], k[str(c)], help=CATEGORY_DESCRIPTION[c])
    st.metric(OVERDUE_LABEL, k["overdue"], help=OVERDUE_DESCRIPTION)
st.caption(f"{k['total']} tasks in your view; the six categories add up to it. Overdue may also be in another tab.")

query = st.text_input("Find a task (ID or name)", key="ready_find", placeholder="e.g. TS-LEG-002 or payroll",
                      help="Filters the contents of every tab below.")


def _found(items: list) -> list:
    return [r for r in items if matches(query, r.task_id, r.name)]


def _visible_id(tid: str | None) -> str:
    return tid if tid else "hidden task"


STATUS_HELP = " · ".join(f"{k_}: {v}" for k_, v in STATUS_DESCRIPTION.items())


def _show(items: list, columns: dict, empty: str) -> None:
    items = _found(items)
    if not items:
        st.caption("No task matches the search." if query else empty)
        return
    st.dataframe(pd.DataFrame([{name: fn(r) for name, fn in columns.items()} for r in items]), hide_index=True,
                 width="stretch", column_config={"Status": st.column_config.TextColumn("Status", help=STATUS_HELP)})


def _in(c: Category) -> list:
    return [r for r in rows if r.group == c]


def _sent(r) -> str:  # noqa: ANN001
    sent = last_sent.get(r.task_id)
    return (_fmt(sent[0]) + (" (dry run)" if sent[1] else "")) if sent else "-"


tab_names = [CATEGORY_LABEL[c] for c in CATEGORY_ORDER] + [OVERDUE_LABEL]
if principal.sees_everything:  # Auto summary tasks: Cutover Manager and Leadership only
    tab_names.append(SUMMARY_LABEL)
tabs = st.tabs(tab_names)
BASE = {"Task ID": lambda r: r.task_id, "Task Name": lambda r: r.name}

with tabs[0]:
    st.caption(CATEGORY_DESCRIPTION[Category.READY_NOTIFIED])
    _show(_in(Category.READY_NOTIFIED), {**BASE, "Status": lambda r: r.status, "Assignee": lambda r: r.primary_email,
                                         "Last notification": _sent, "Note": lambda r: r.category_note,
                                         "Planned end": lambda r: _fmt(r.planned_end),
                                         "Next follow-up": lambda r: (f"{r.next_followup} at {_fmt(r.next_followup_at)}"
                                                                      if r.next_followup else "-")},
          "No task is waiting for an assignee's reply.")
with tabs[1]:
    st.caption(CATEGORY_DESCRIPTION[Category.WAITING])
    _show(_in(Category.WAITING), {**BASE, "Blocking predecessors": lambda r: ", ".join(
        f"{b.task_id} ({b.status or 'not in plan'})" if b.task_id else "hidden task" for b in r.blockers) or "-",
        "Planned start": lambda r: _fmt(r.planned_start), "Why waiting": lambda r: r.category_note},
        "No task is waiting.")
with tabs[2]:
    st.caption(CATEGORY_DESCRIPTION[Category.BLOCKED])
    _show(_in(Category.BLOCKED), {**BASE, "Status": lambda r: r.status,
                                  "Reason": lambda r: r.category_note or r.status_reason or "-",
                                  "Evidence (latest comment)": lambda r: r.last_comment or "-",
                                  "Assignee": lambda r: r.primary_email},
          "Nothing is blocked.")
    st.caption("Release a Blocked or On Hold - Manager task with Status override above (Cutover Manager). A "
               "quarantined task needs the plan fixed and reloaded.")
with tabs[3]:
    st.caption(CATEGORY_DESCRIPTION[Category.UNASSIGNED])
    _show(_in(Category.UNASSIGNED), {**BASE, "Planned start": lambda r: _fmt(r.planned_start),
                                     "Planned end": lambda r: _fmt(r.planned_end)},
          "Every ready task has an assignee.")
with tabs[4]:
    st.caption(CATEGORY_DESCRIPTION[Category.HELD])
    _show(_in(Category.HELD), {**BASE, "Assignee": lambda r: r.primary_email or "-",
                               "Planned start": lambda r: _fmt(r.planned_start)},
          "Nothing is held: the pause is off." if not paused else "No ready task is held.")
with tabs[5]:
    st.caption(CATEGORY_DESCRIPTION[Category.COMPLETED])
    _show(_in(Category.COMPLETED), {**BASE, "Actual end": lambda r: _fmt(r.actual_end),
                                    "Planned end": lambda r: _fmt(r.planned_end)},
          "Nothing is completed yet.")
with tabs[6]:
    st.caption(OVERDUE_DESCRIPTION)
    overdue = sorted((r for r in rows if r.overdue), key=lambda r: -r.minutes_late)
    _show(overdue, {**BASE, "Status": lambda r: r.status, "Category": lambda r: CATEGORY_LABEL[r.group],
                    "Planned end": lambda r: _fmt(r.planned_end) + (" (derived)" if r.planned_end_derived else ""),
                    "Minutes late": lambda r: r.minutes_late},
          "Nothing is overdue.")
    with section("Follow-ups", "Reminder and escalation ladder of one overdue task; run it now",
                 key="sec_ready_followups", count=len(overdue_options(all_rows)), icon=":material/stairs:"):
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
                fr = followups.run_now(engine, make_mail_provider(settings, engine, clock), settings, clock,
                                       actor=ACTOR)
            except ValueError as exc:
                _flash("warning", f"Follow-ups not run: {exc}")
            if fr.paused:
                _flash("warning", "Global pause is on: no follow-ups were sent.")
            fired = ", ".join(f"{t} {st_} {n} ({o})" for t, st_, n, o in fr.fired) or "nothing due"
            _flash("success", f"Follow-ups: {fired}")
        render_ladder(principal, all_rows, now, settings, paused=paused, key="ladder_task_ready")


if principal.sees_everything:
    with tabs[7]:
        st.caption(SUMMARY_DESCRIPTION)
        _show(summaries, {**BASE, "Status": lambda r: summary_label(r),
                          "Planned start": lambda r: _fmt(r.planned_start),
                          "Planned end": lambda r: _fmt(r.planned_end)},
              "No Auto summary tasks in the plan.")

with section("Status values", "What each task status means", key="sec_ready_statuses", icon=":material/help:"):
    st.dataframe(pd.DataFrame([{"Status": k_, "Meaning": v} for k_, v in STATUS_DESCRIPTION.items()]),
                 hide_index=True, width="stretch")

st.caption(f"Evaluated at {now.astimezone(tz):%Y-%m-%d %H:%M} ({settings.timezone}) · {len(rows)} tasks")
