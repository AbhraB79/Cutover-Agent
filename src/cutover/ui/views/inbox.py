"""Simulated Inbox (mock mail only).

Pick a person, read the emails the agent sent them, and reply as that person:
the reply is stored as an inbound message with the [CUT:<ID>] subject tag, just
like a real reply would arrive over IMAP. Shows how the agent read each reply
(interpretations: LLM intent + the deterministic decision). Also lists all
notifications and lets the Cutover Manager Resend ones left 'reserved' (agent
stopped mid-send) or 'failed'.

Email bodies are untrusted text: shown as plain text only, never as markdown/HTML.

Phase 11 test cycles: the mailbox shows the test in progress. "Interpretation" and "Notification"
are expanders with the test in progress first, then every old test with its date; old tests can
be deleted from the Notification expander (mock providers, unlocked Cutover Manager, typed DELETE;
the agent executes it).

Access (Phase 9): the Cutover Manager sees every mailbox; an Assignee sees only their
own; other viewers see the interpretations and notifications of tasks in their view.
Every button (run now, simulated reply, Resend) needs the unlocked Cutover Manager.
"""

from __future__ import annotations

import pandas as pd
import streamlit as st
from sqlalchemy import false, or_, select
from sqlalchemy.orm import Session

from cutover.adapters.llm import make_llm_client
from cutover.adapters.mail_factory import make_mail_provider
from cutover.adapters.mail_mock import simulate_reply
from cutover.clock import SimulatedClock
from cutover.config import get_settings
from cutover.adapters.plan_excel import ExcelPlanSource
from cutover.db import Interpretation, Message, Notification, Person, Task, current_cycle_id
from cutover.engine import handlers
from cutover.engine.notifier import RESENDABLE, resend_notification, run_now
from cutover.engine.access import Role, visible_task_ids
from cutover.ui.common import get_engine, local, md_escape
from cutover.ui.guard import actor, can_write, locked_note
from cutover.ui.old_tests import DeleteControls, current_header, cycles, old_header
from cutover.ui.viewer import viewer_sidebar
REPLY_KINDS = ["DONE", "BLOCKED", "UNAVAILABLE", "(free text only)"]

settings = get_settings()
engine = get_engine()
clock = SimulatedClock(engine, settings.tz)
is_mock = settings.mail_provider == "mock"

st.title("Simulated Inbox")
principal = viewer_sidebar()
if principal is None:
    st.info("Pick a valid viewer in the sidebar.")
    st.stop()
WRITE = can_write(principal)
ACTOR = actor(principal)
ME = (principal.email or "").lower()
with Session(engine) as _s:
    VISIBLE = visible_task_ids(_s, principal)
if "inbox_flash" in st.session_state:
    kind, msg = st.session_state.pop("inbox_flash")
    getattr(st, kind)(msg)
if not is_mock:
    st.warning(f"MAIL_PROVIDER is '{settings.mail_provider}': simulated replies are disabled.")


def _flash(kind: str, msg: str) -> None:
    st.session_state["inbox_flash"] = (kind, msg)
    st.rerun()


# --- manual notifier run ------------------------------------------------------------

if WRITE:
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

    if st.button("Process replies now", key="run_replies"):
        try:
            rr = handlers.run_now(engine, make_mail_provider(settings, engine, clock), make_llm_client(settings),
                                  settings, clock, ExcelPlanSource(settings.plan_path), actor=ACTOR)
        except ValueError as exc:
            _flash("warning", f"Replies not processed: {exc}")
        if rr.paused:
            _flash("warning", "Global pause is on: replies were not processed.")
        done = ", ".join(f"{t or '(no task)'} → {a}" for t, a in rr.processed) or "nothing new"
        extra = f"; plan update failed for {', '.join(rr.plan_errors)}" if rr.plan_errors else ""
        _flash("success", f"Replies processed: {done} (LLM calls: {rr.llm_calls}){extra}")
else:
    locked_note("Run notifier / Process replies now")

with Session(engine) as s:
    recipients = set(s.scalars(select(Message.to_addr).where(Message.direction == "out")))
    people = set(s.scalars(select(Person.email)))
    assignees = set(s.scalars(select(Task.primary_email).where(Task.primary_email.is_not(None))))
    task_names = dict(s.execute(select(Task.task_id, Task.name)).all())
options = sorted({e for e in recipients | people | assignees | set(settings.allowlist_emails) if e})
if principal.role != Role.CUTOVER_MANAGER:  # nobody else may read other people's mail
    options = [ME] if ME else []

# --- mailbox ----------------------------------------------------------------------

if not options:
    st.info("Nobody to show yet: import a plan with Primary Email addresses (or a People sheet)."
            if principal.role == Role.CUTOVER_MANAGER else
            "Mailboxes are personal: view as an Assignee to see your own, or as the Cutover Manager.")
else:
    person = st.selectbox("Person", options, key="inbox_person")
    st.caption("The test in progress. Emails of old tests are kept under Notification → Old test.")
    with Session(engine) as s:
        msgs = list(s.scalars(select(Message)
                              .where(Message.cycle_id == current_cycle_id(s),
                                     or_(Message.to_addr == person, Message.from_addr == person))
                              .order_by(Message.id.desc())))
    received = [m for m in msgs if m.direction == "out"]
    replies = [m for m in msgs if m.direction == "in"]

    st.subheader(f"Emails to {person} ({len(received)})")
    if not received:
        st.caption("No emails sent to this person yet.")
    for m in received:
        flag = " · DRY RUN (not delivered)" if m.dry_run else ""
        with st.expander(f"{local(m.sim_utc)} · {md_escape(m.subject)}{flag}"):  # subject = untrusted
            st.caption(f"From {m.from_addr} · provider {m.provider} · id {m.message_id}")
            st.text(m.body)

    if replies:
        st.subheader(f"Replies from {person} ({len(replies)})")
        with Session(engine) as s:
            interp = {i.message_id: i for i in s.scalars(select(Interpretation).where(
                Interpretation.message_id.in_([m.message_id for m in replies])))}
        st.dataframe(pd.DataFrame([{
            "When (sim)": local(m.sim_utc), "Task": m.task_id, "Subject": m.subject, "Body": m.body,
            "Intent": interp[m.message_id].intent if m.message_id in interp else None,
            "Confidence": interp[m.message_id].confidence if m.message_id in interp else None,
            "Decision": interp[m.message_id].decision if m.message_id in interp else "(not processed yet)",
            "Evidence ok": interp[m.message_id].evidence_ok if m.message_id in interp else None,
            "Summary": interp[m.message_id].summary if m.message_id in interp else None,
        } for m in replies]), hide_index=True, width="stretch")

    if WRITE:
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
    else:
        locked_note("Reply as this person (simulation)")

# --- Interpretation / Notification, per test cycle -------------------------------------------------

CURRENT, OLDS, DELETED = cycles(engine)
TZ = settings.timezone
DELETE = DeleteControls(engine, settings, clock, actor=ACTOR, unlocked=WRITE, prefix="inbox", flash=_flash)


def _interpretations(cycle_id: int) -> None:
    with Session(engine) as s:
        rows = list(s.scalars(select(Interpretation).where(Interpretation.cycle_id == cycle_id)
                              .order_by(Interpretation.id.desc()).limit(200)))
    if not principal.sees_everything:
        rows = [i for i in rows if i.task_id in VISIBLE or (ME and (i.sender or "").lower() == ME)]
    if not rows:
        st.caption("No replies processed in this test.")
        return
    # a dataframe shows every cell as plain text: untrusted reply text is never rendered as markup
    st.dataframe(pd.DataFrame([{
        "When (sim)": local(i.sim_utc), "Task": i.task_id or "(no task)", "Sender": i.sender,
        "Intent": i.intent or "not classified",
        "Confidence": f"{i.confidence:.2f}" if i.confidence is not None else "-",
        "Decision": i.decision, "Why": i.decision_reason, "Summary": i.summary, "Evidence": i.evidence_quote,
        "Evidence ok": i.evidence_ok, "Issue": i.issue_description, "Support team": i.suggested_support_team,
        "Available": i.available_from, "Model": i.model,
        "Tokens in/out": f"{i.input_tokens}/{i.output_tokens}" if i.model else None, "Error": i.error,
        "Message id": i.message_id,
    } for i in rows]), hide_index=True, width="stretch")


def _notifications(cycle_id: int, *, current: bool) -> None:
    with Session(engine) as s:
        notes = list(s.scalars(select(Notification).where(Notification.cycle_id == cycle_id)
                               .order_by(Notification.id.desc())))
    if not principal.sees_everything:
        notes = [n for n in notes if n.task_id in VISIBLE or (ME and n.recipient == ME)]
    for n in (n for n in notes if current and WRITE and n.state in RESENDABLE):  # old tests are never resent
        if n.state == "reserved":
            why = ("the agent stopped in the middle of sending; the email may or may not have been delivered. "
                   "Check with the assignee before resending.")
        else:
            why = f"sending failed: {n.reason}"
        st.warning(md_escape(f"{n.task_id or '(no task)'} → {n.recipient or '(no address)'}: {n.kind} notification "
                             f"is '{n.state}' — {why}"))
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
        st.caption("No notifications in this test.")
    if not current:
        _old_emails(cycle_id)


def _old_emails(cycle_id: int) -> None:
    """An old test's emails: all of them for the Cutover Manager, otherwise only the viewer's own."""
    with Session(engine) as s:
        q = select(Message).where(Message.cycle_id == cycle_id).order_by(Message.id.desc()).limit(500)
        if principal.role != Role.CUTOVER_MANAGER:
            q = q.where(or_(Message.to_addr == ME, Message.from_addr == ME)) if ME else q.where(false())
        mails = list(s.scalars(q))
    if mails:
        st.caption(f"Emails of this test ({len(mails)})")
        st.dataframe(pd.DataFrame([{
            "When (sim)": local(m.sim_utc), "Direction": m.direction, "From": m.from_addr, "To": m.to_addr,
            "Task": m.task_id, "Subject": m.subject, "Body": m.body, "Dry run": m.dry_run,
        } for m in mails]), hide_index=True, width="stretch")


with st.expander("Interpretation"):
    st.caption("How the agent read each reply. The LLM only fills Intent/Confidence/Summary/Evidence; the "
               "Decision is made by fixed rules. Anything doubtful goes 'On Hold - Manager': release it with a "
               "status override on the Readiness page.")
    current_header(CURRENT, TZ)
    _interpretations(CURRENT.id)
    for c in OLDS:
        old_header(c, TZ)
        _interpretations(c.id)
    if OLDS:
        st.caption("Old tests are deleted under Notification.")

with st.expander("Notification"):
    st.caption("Every email the agent decided to send (sent, dry run, skipped, failed), per test. Reserved or "
               "failed ones of the test in progress can be resent by the Cutover Manager.")
    current_header(CURRENT, TZ)
    _notifications(CURRENT.id, current=True)
    if OLDS:
        DELETE.confirm_box()
    for c in OLDS:
        old_header(c, TZ)
        _notifications(c.id, current=False)
        DELETE.button(c)
    DELETE.all_button(OLDS)
    if OLDS and DELETE.refusal:
        st.caption(f"Old tests cannot be deleted here: {DELETE.refusal}")
    if DELETED:
        st.caption(f"{DELETED} old test(s) deleted (their audit events are kept in the Audit log).")
