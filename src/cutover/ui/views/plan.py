"""Plan & Validation page (FR-01).

Lets the Cutover Manager validate or import the plan at PLAN_PATH and inspect
the result: import report, tasks with sections, dependencies, quarantine,
people / support teams and the import history.

Layout (Phase 10): report tiles stay visible; every list is a collapsed section.

Access (Phase 9): People details, support teams and audit JSON are coordinator data, so
the page is for the Cutover Manager and Leadership; Validate / Import need the unlocked
Cutover Manager.
"""

from __future__ import annotations

import json
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd
import streamlit as st
from sqlalchemy import select
from sqlalchemy.orm import Session

from cutover.adapters.plan_excel import ExcelPlanSource
from cutover.clock import SimulatedClock
from cutover.config import get_settings
from cutover.db import Event, Person, PlanImport, SupportTeam, Task, TaskDep
from cutover.engine.plan_import import ImportReport
from cutover.engine.plan_store import latest_import, report_of, run_import, validate_plan
from cutover.ui.common import get_engine, local
from cutover.ui.guard import actor, can_write, locked_note
from cutover.ui.layout import section
from cutover.ui.viewer import viewer_sidebar

settings = get_settings()
engine = get_engine()

st.title("Plan & Validation")
principal = viewer_sidebar()
if principal is None or not principal.sees_everything:
    st.info("This page is for the Cutover Manager and Leadership. Your tasks are on the Dashboard.")
    st.stop()
WRITE = can_write(principal)

# --- source and actions -------------------------------------------------------

plan_path = Path(settings.plan_path)
if plan_path.exists():
    mtime = datetime.fromtimestamp(plan_path.stat().st_mtime, UTC).replace(tzinfo=None)
    st.caption(f"Plan file: `{plan_path}` · modified {local(mtime)} · {plan_path.stat().st_size:,} bytes")
else:
    st.error(f"Plan file not found: `{plan_path}` (set PLAN_PATH; ./data is mounted at /data)")

strict = st.toggle(
    "Strict import (fail on any unknown predecessor, cycle or duplicate Task ID)",
    value=settings.import_strict,
    help=f"Default from IMPORT_STRICT={str(settings.import_strict).lower()}. Off: affected tasks and "
         "their dependents are quarantined and the rest is imported.",
)
run_settings = settings.model_copy(update={"import_strict": strict})

do_validate = do_import = False
if WRITE:
    c1, c2, _ = st.columns([1, 1, 4])
    do_validate = c1.button("Validate only", disabled=not plan_path.exists(),
                            help="Apply all rules and show the report. The database is not changed.")
    do_import = c2.button("Import plan", type="primary", disabled=not plan_path.exists(),
                          help="Validate and save tasks, dependencies and people. Agent-owned status is kept.")
else:
    locked_note("Validate / Import plan")

if do_validate or do_import:
    try:
        source = ExcelPlanSource(plan_path)
        if do_validate:
            st.session_state["validation"] = validate_plan(source, run_settings).to_dict()
        else:
            st.session_state.pop("validation", None)
            rep = run_import(engine, source, run_settings, SimulatedClock(engine, settings.tz),
                             actor=actor(principal))
            (st.success if rep.ok else st.error)(
                f"Import {'saved' if rep.ok else 'FAILED, nothing changed'}: "
                f"{rep.counts.get('tasks', 0)} tasks, {rep.counts.get('errors', 0)} errors, "
                f"{rep.counts.get('warnings', 0)} warnings")
    except Exception as exc:  # unreadable file etc.: show it, don't crash the page
        st.error(f"Could not read the plan file ({type(exc).__name__}). Check that it is a valid .xlsx "
                 "and not open with a lock; details are in the agent log.")


# --- report rendering ---------------------------------------------------------


def _items_df(items) -> pd.DataFrame:
    return pd.DataFrame(
        [{"Sheet row": i.sheet_row, "Row #": i.row_no, "Task ID": i.task_id, "Code": i.code, "Message": i.message}
         for i in items]
    )


def render_report(report: ImportReport, prefix: str) -> None:
    """Tiles visible, lists collapsed. prefix keeps widget keys unique: the report renders twice
    (validation result and latest import)."""
    if not report.ok:
        st.error(f"FAILED: {report.fatal}")
    c = report.counts
    cols = st.columns(8)
    for col, (label, key) in zip(cols, [
        ("Tasks", "tasks"), ("Section headers", "headers"), ("Invalid rows", "invalid"),
        ("Merged extra rows", "continuation_rows"), ("Dependencies", "dependencies"),
        ("Quarantined", "quarantined"), ("Errors", "errors"), ("Warnings", "warnings"),
    ], strict=True):
        col.metric(label, c.get(key, 0))

    with section("Errors", "Rows the import rejected; fix them in the plan file and re-import",
                 key=f"{prefix}_errors", count=len(report.errors), icon=":material/error:"):
        if report.errors:
            st.dataframe(_items_df(report.errors), hide_index=True, width="stretch")
        else:
            st.caption("No errors.")
    with section("Quarantined tasks", "Never become ready until the plan is fixed and re-imported",
                 key=f"{prefix}_quarantine", count=len(report.quarantined), icon=":material/lock:"):
        if report.quarantined:
            st.dataframe(pd.DataFrame([{"Task ID": k, "Reason": v} for k, v in report.quarantined.items()]),
                         hide_index=True, width="stretch")
        else:
            st.caption("No task is quarantined.")
    with section("Additional teams for merged rows", "Extra teams from continuation rows (informational, "
                 "not used for emails)", key=f"{prefix}_extra", count=len(report.extra_teams),
                 icon=":material/group_add:"):
        if report.extra_teams:
            st.dataframe(pd.DataFrame([{"Task ID": k, "Additional team(s)": "; ".join(v)}
                                       for k, v in report.extra_teams.items()]), hide_index=True, width="stretch")
        else:
            st.caption("No merged rows with extra teams.")
    with section("Warnings by type", "Problems the import worked around, grouped by warning code",
                 key=f"{prefix}_warnings", count=len(report.warnings), icon=":material/warning:"):
        if report.warnings:
            by_code = sorted(Counter(w.code for w in report.warnings).items(), key=lambda kv: -kv[1])
            st.dataframe(pd.DataFrame([{"Code": c, "Count": n} for c, n in by_code]), hide_index=True)
            for tab, (code, _) in zip(st.tabs([f"{c} ({n})" for c, n in by_code]), by_code, strict=True):
                with tab:
                    st.dataframe(_items_df([w for w in report.warnings if w.code == code]),
                                 hide_index=True, width="stretch")
        else:
            st.caption("No warnings.")


if "validation" in st.session_state:
    st.subheader("Validation result (not saved)")
    render_report(ImportReport.from_dict(st.session_state["validation"]), "val")

with Session(engine) as s:
    last = latest_import(s)
    st.subheader("Latest import")
    if last is None:
        st.info("No import yet. Click **Import plan**.")
    else:
        st.caption(f"#{last.id} · {local(last.real_utc, '%Y-%m-%d %H:%M:%S')} · by {last.actor} · "
                   f"source {last.source} · strict={last.strict}")
        render_report(report_of(last), "last")

    tasks = list(s.scalars(select(Task).order_by(Task.sheet_row)))
    deps = list(s.scalars(select(TaskDep)))
    people = list(s.scalars(select(Person).order_by(Person.email)))
    teams = list(s.scalars(select(SupportTeam).order_by(SupportTeam.key)))
    imports = list(s.scalars(select(PlanImport).order_by(PlanImport.id.desc()).limit(50)))
    events = list(s.scalars(select(Event).where(Event.entity_type.in_(["plan", "task"]))
                            .order_by(Event.id.desc()).limit(200)))

# --- database contents --------------------------------------------------------

t_tasks, t_deps, t_people, t_hist, t_events = st.tabs(
    ["Tasks", "Dependencies", "People & support teams", "Import history", "Audit events"])

with t_tasks:
    with section("Tasks", "Every imported task with section, stream, assignees and schedule; filter and search",
                 key="sec_plan_tasks", count=len(tasks), icon=":material/list:"):
        if not tasks:
            st.info("No tasks in the database.")
        else:
            df = pd.DataFrame([{
                "Task ID": t.task_id, "Row #": t.row_no, "Section": t.section or "", "Task Name": t.name,
                "System": t.system, "Phase": t.phase, "Stream": t.stream, "Team": t.team,
                "Extra teams": t.extra_teams, "Status": t.status, "Assigned To": t.assigned_to,
                "Primary Email": t.primary_email, "Backup": t.backup, "Predecessors": t.predecessors_raw,
                "Planned start": local(t.planned_start_utc), "Planned end": local(t.planned_end_utc),
                "Duration (min)": t.duration_min, "Critical": t.critical, "Quarantined": t.quarantined,
                "Quarantine reason": t.quarantine_reason, "Removed": t.removed,
            } for t in tasks])
            f1, f2, f3, f4 = st.columns([2, 2, 2, 1])
            sections = f1.multiselect("Section", sorted(df["Section"].unique()))
            streams = f2.multiselect("Stream", sorted(df["Stream"].dropna().unique()))
            search = f3.text_input("Search ID / name")
            only_q = f4.checkbox("Only quarantined")
            show_removed = f4.checkbox("Show removed")
            view = df
            if sections:
                view = view[view["Section"].isin(sections)]
            if streams:
                view = view[view["Stream"].isin(streams)]
            if search:
                mask = view["Task ID"].str.contains(search, case=False, regex=False) | \
                       view["Task Name"].str.contains(search, case=False, regex=False)
                view = view[mask]
            if only_q:
                view = view[view["Quarantined"]]
            if not show_removed:
                view = view[~view["Removed"]]
            st.caption(f"{len(view)} of {len(df)} tasks · times in {settings.timezone}")
            st.dataframe(view, hide_index=True, width="stretch")

with t_deps:
    with section("Task dependencies", "Pick a task to see what must finish first and what waits on it",
                 key="sec_plan_deps", count=len(deps), icon=":material/account_tree:"):
        if not tasks:
            st.info("No tasks in the database.")
        else:
            names = {t.task_id: t.name for t in tasks}
            st.caption(f"{len(deps)} dependency links")
            pick = st.selectbox("Task", [t.task_id for t in tasks],
                                format_func=lambda i: f"{i} — {names.get(i, '')}")
            preds = [d.depends_on for d in deps if d.task_id == pick]
            succs = [d.task_id for d in deps if d.depends_on == pick]
            a, b = st.columns(2)
            a.markdown("**Must finish first (predecessors)**")
            a.dataframe(pd.DataFrame({"Task ID": preds, "Task Name": [names.get(p) for p in preds]}),
                        hide_index=True, width="stretch")
            b.markdown("**Waiting on this task (successors)**")
            b.dataframe(pd.DataFrame({"Task ID": succs, "Task Name": [names.get(x) for x in succs]}),
                        hide_index=True, width="stretch")

with t_people:
    with section("People and support teams", "People sheet (managers, roles) and support team mailboxes",
                 key="sec_plan_people", count=len(people) + len(teams), icon=":material/groups:"):
        a, b = st.columns(2)
        a.markdown(f"**People** ({len(people)})")
        a.dataframe(pd.DataFrame([{"Email": p.email, "Name": p.name, "Manager": p.manager_email,
                                   "Level": p.level, "Role": p.role} for p in people]),
                    hide_index=True, width="stretch")
        b.markdown(f"**Support teams** ({len(teams)})")
        b.dataframe(pd.DataFrame([{"Key": t.key, "Email": t.email} for t in teams]), hide_index=True, width="stretch")

with t_hist:
    with section("Import history", "The last 50 plan imports with their counts",
                 key="sec_plan_hist", count=len(imports), icon=":material/history:"):
        st.dataframe(pd.DataFrame([{
            "#": i.id, "When": local(i.real_utc, "%Y-%m-%d %H:%M:%S"), "By": i.actor, "Source": i.source,
            "OK": i.ok, "Strict": i.strict,
            **{k: v for k, v in json.loads(i.report_json)["counts"].items()
               if k in ("tasks", "invalid", "quarantined", "errors", "warnings")},
        } for i in imports]), hide_index=True, width="stretch")

with t_events:
    with section("Audit events", "Latest 200 plan and task audit events (append-only)",
                 key="sec_plan_events", count=len(events), icon=":material/receipt_long:"):
        st.dataframe(pd.DataFrame([{
            "#": e.id, "When": local(e.real_utc, "%Y-%m-%d %H:%M:%S"), "Actor": e.actor, "Type": e.event_type,
            "Entity": e.entity_id, "Before": e.before_json, "After": e.after_json, "Reason": e.reason,
        } for e in events]), hide_index=True, width="stretch")
