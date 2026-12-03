"""Simulated Inbox (mock mail only).

Pick a person, read the emails the agent sent them, and reply as that person:
the reply is stored as an inbound message with the [CUT:<ID>] subject tag, just
like a real reply would arrive over IMAP. Also lists all notifications and lets
the Cutover Manager Resend ones left 'reserved' (agent stopped mid-send) or 'failed'.

Email bodies are untrusted text: shown as plain text only, never as markdown/HTML.
"""

from __future__ import annotations

import pandas as pd
import streamlit as st
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from cutover.adapters.mail_factory import make_mail_provider
from cutover.adapters.mail_mock import simulate_reply
from cutover.clock import SimulatedClock
from cutover.config import get_settings
from cutover.db import Message, Notification, Person, Task
from cutover.engine.notifier import RESENDABLE, resend_notification, run_now
from cutover.ui.common import get_engine, local

ACTOR = "ui"  # no login yet
REPLY_KINDS = ["DONE", "BLOCKED", "UNAVAILABLE", "(free text only)"]

settings = get_settings()
engine = get_engine()
clock = SimulatedClock(engine, settings.tz)
is_mock = settings.mail_provider == "mock"

st.title("Simulated Inbox")
if "inbox_flash" in st.session_state:
    kind, msg = st.session_state.pop("inbox_flash")
    getattr(st, kind)(msg)
if not is_mock:
    st.warning(f"MAIL_PROVIDER is '{settings.mail_provider}': simulated replies are disabled.")


def _flash(kind: str, msg: str) -> None:
    st.session_state["inbox_flash"] = (kind, msg)
    st.rerun()


# --- manual notifier run ------------------------------------------------------------

st.caption(f"The agent emails ready tasks automatically every {settings.poll_interval_seconds}s. "
           "Use the button to run it now (same rules: pause, allow-list, one email per task).")
if st.button("Run notifier now", key="run_notifier"):
    try:
        rep = run_now(engine, make_mail_provider(settings, engine, clock), settings, clock, actor=ACTOR)
    except ValueError as exc:  # e.g. MAIL_PROVIDER not available
        _flash("warning", f"Notifier not run: {exc}")
    if rep.paused:
        _flash("warning", "Global pause is on: nothing was sent.")
    parts = [f"sent {len(rep.sent)}" + (f" ({', '.join(rep.sent)})" if rep.sent else "")]
    if rep.skipped:
        parts.append(f"skipped {len(rep.skipped)} ({', '.join(t for t, _ in rep.skipped)})")
    if rep.dry_run:
        parts.append(f"dry run {len(rep.dry_run)}")
    if rep.failed:
        parts.append(f"failed {len(rep.failed)} ({', '.join(rep.failed)})")
    if rep.auto_paused:
        parts.append("hourly cap reached: agent auto-paused")
    _flash("success", "Notifier run: " + "; ".join(parts))


with Session(engine) as s:
    recipients = set(s.scalars(select(Message.to_addr).where(Message.direction == "out")))
    people = set(s.scalars(select(Person.email)))
    assignees = set(s.scalars(select(Task.primary_email).where(Task.primary_email.is_not(None))))
    task_names = dict(s.execute(select(Task.task_id, Task.name)).all())
options = sorted({e for e in recipients | people | assignees | set(settings.allowlist_emails) if e})

# --- mailbox ----------------------------------------------------------------------

if not options:
    st.info("Nobody to show yet: import a plan with Primary Email addresses (or a People sheet).")
else:
    person = st.selectbox("Person", options, key="inbox_person")
    with Session(engine) as s:
        msgs = list(s.scalars(select(Message)
                              .where(or_(Message.to_addr == person, Message.from_addr == person))
                              .order_by(Message.id.desc())))
    received = [m for m in msgs if m.direction == "out"]
    replies = [m for m in msgs if m.direction == "in"]

    st.subheader(f"Emails to {person} ({len(received)})")
    if not received:
        st.caption("No emails sent to this person yet.")
    for m in received:
        flag = " · DRY RUN (not delivered)" if m.dry_run else ""
        with st.expander(f"{local(m.sim_utc)} · {m.subject}{flag}"):
            st.caption(f"From {m.from_addr} · provider {m.provider} · id {m.message_id}")
            st.text(m.body)

    if replies:
        st.subheader(f"Replies from {person} ({len(replies)})")
        st.dataframe(pd.DataFrame([{
            "When (sim)": local(m.sim_utc), "Task": m.task_id, "Subject": m.subject, "Body": m.body,
            "Read by agent": m.fetched,
        } for m in replies]), hide_index=True, width="stretch")

    st.subheader("Reply as this person")
    emailed = list(dict.fromkeys(m.task_id for m in received if m.task_id))
    others = sorted(t for t in task_names if t not in emailed)
    with st.form("reply_form", clear_on_submit=True):
        r1, r2 = st.columns([3, 2])
        task_id = r1.selectbox("Task", emailed + others, key="reply_task",
                               format_func=lambda t: f"{t} — {task_names.get(t, '')}"
                               + ("" if t in emailed else "  (not emailed to this person)"))
        kind = r2.selectbox("Reply", REPLY_KINDS, key="reply_kind")
        text = st.text_area("Message", key="reply_text", placeholder="e.g. BLOCKED: interface IF-12 not responding")
        submitted = st.form_submit_button("Send reply", disabled=not is_mock)
    if submitted:
        body = text.strip() if kind == REPLY_KINDS[-1] else f"{kind}\n\n{text.strip()}".strip()
        try:
            msg = simulate_reply(engine, clock, task_id, person, body)
            _flash("success", f"Reply stored for {msg.task_id}: {msg.subject}")
        except ValueError as exc:
            _flash("warning", f"Not stored: {exc}")

# --- notifications --------------------------------------------------------------------

st.subheader("Notifications")
with Session(engine) as s:
    notes = list(s.scalars(select(Notification).order_by(Notification.id.desc())))

for n in (n for n in notes if n.state in RESENDABLE):
    if n.state == "reserved":
        why = ("the agent stopped in the middle of sending; the email may or may not have been delivered. "
               "Check with the assignee before resending.")
    else:
        why = f"sending failed: {n.reason}"
    st.warning(f"{n.task_id} → {n.recipient}: notification is '{n.state}' — {why}")
    c1, c2 = st.columns([4, 1])
    reason = c1.text_input("Reason for resend (required)", key=f"resend_reason_{n.id}")
    if c2.button("Resend", key=f"resend_{n.id}"):
        try:
            mid = resend_notification(engine, make_mail_provider(settings, engine, clock), settings, clock, n.id,
                                      actor=ACTOR, reason=reason)
            _flash("success", f"Resent {n.task_id} to {n.recipient} ({mid})")
        except (ValueError, KeyError, RuntimeError) as exc:
            _flash("warning", f"Not resent: {exc}")

if notes:
    st.dataframe(pd.DataFrame([{
        "Task": n.task_id, "Kind": n.kind, "#": n.sequence, "Recipient": n.recipient, "State": n.state,
        "Reason": n.reason, "Provider": n.provider, "Updated": local(n.updated_utc),
    } for n in notes]), hide_index=True, width="stretch")
else:
    st.caption("No notifications yet.")
