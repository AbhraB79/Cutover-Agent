"""Audit log (read-only): the newest events of the append-only `events` table.

For the Cutover Manager and Leadership only. The rule is enforced in code twice: this
page stops for other roles before loading anything, and engine.queries.audit_log()
raises AccessError for them anyway. Each row shows only whitelisted fields plus the
reason, redacted (email addresses masked, secrets removed) and shortened: never email
bodies, subjects, comments or prompts. Times are shown in TIMEZONE.
"""

from __future__ import annotations

import pandas as pd
import streamlit as st
from sqlalchemy import select
from sqlalchemy.orm import Session

from cutover.config import get_settings
from cutover.db import Task
from cutover.engine.queries import AUDIT_LIMITS, audit_log
from cutover.ui.common import get_readonly_engine, md_escape
from cutover.ui.viewer import viewer_sidebar

settings = get_settings()
ALL = "All tasks"
SECRETS = tuple(v.get_secret_value() for v in (settings.anthropic_api_key, settings.mail_password,
                                               settings.ui_admin_password) if v.get_secret_value())

st.title("Audit log")
principal = viewer_sidebar()
if principal is None:
    st.info("Pick a valid viewer in the sidebar.")
    st.stop()
if not principal.sees_everything:
    st.info("The audit log is for the Cutover Manager and Leadership only.")
    st.stop()

st.caption(f"Viewing as **{md_escape(principal.label)}** · newest first · times in {settings.timezone} · "
           "read-only; email text, comments and secrets are never shown.")

with Session(get_readonly_engine()) as s:
    task_ids = list(s.scalars(select(Task.task_id).order_by(Task.task_id)))
c1, c2 = st.columns([3, 1])
picked = c1.selectbox("Task ID", [ALL, *task_ids], key="audit_task")
limit = c2.selectbox("Show", AUDIT_LIMITS, index=1, key="audit_limit", format_func=lambda n: f"newest {n}")

with Session(get_readonly_engine()) as s:
    rows = audit_log(s, principal, settings.tz, task_id=None if picked == ALL else picked, limit=limit,
                     secrets=SECRETS)

if rows:
    st.dataframe(pd.DataFrame([{
        "Time (simulated)": r.sim_time, "Recorded (real)": r.real_time, "Task ID": r.task_id or "-",
        "Event type": r.event_type, "Actor": r.actor, "Detail": r.detail,
    } for r in rows]), hide_index=True, width="stretch")
    st.caption(f"{len(rows)} event(s)")
else:
    st.caption("No events.")
