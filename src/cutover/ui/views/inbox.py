"""Simulated Inbox (mock mail only).

Two collapsed sections (leadership requirement 9), each with the test in progress first and
one collapsed "Old Test" group per finished cycle (ui/old_tests.py):
- Interpretation: how the agent read each reply (LLM intent + the deterministic decision). In
  the test in progress: "Process replies now", the selected person's replies and "Reply as this
  person" (stored as an inbound message with the [CUT:<ID>] tag, like a real reply over IMAP).
- Notification: every email decision (sent, dry run, skipped, failed) and the emails to the
  selected person. In the test in progress: "Run notifier now" and Resend for 'reserved' (agent
  stopped mid-send) or 'failed' ones. "Delete old-test messages permanently" (mock only).
Old tests are read-only. Replies and the reply processor only ever see the test in progress
(the mock mailbox fetches and threads by the current cycle).

Email bodies are untrusted text: shown as plain text only (st.text / dataframe cells).

Access (Phase 9): the Cutover Manager sees every mailbox; an Assignee sees only their own;
other viewers see the interpretations and notifications of tasks in their view. Every button
(run now, simulated reply, Resend, delete) needs the unlocked Cutover Manager.
"""

from __future__ import annotations

import pandas as pd
import streamlit as st
from sqlalchemy import false, or_, select
from sqlalchemy.orm import Session

from cutover.adapters.llm import make_llm_client
from cutover.adapters.mail_factory import make_mail_provider
from cutover.adapters.mail_mock import simulate_reply
from cutover.adapters.plan_excel import make_plan_source
from cutover.clock import SimulatedClock
from cutover.config import get_settings
from cutover.db import Interpretation, Message, Notification, Person, Task
from cutover.engine import handlers
from cutover.engine.access import Role, visible_task_ids
from cutover.engine.notifier import RESENDABLE, resend_notification, run_now
from cutover.ui.common import get_engine, local, md_escape
from cutover.ui.guard import actor, can_write, locked_note
from cutover.ui.layout import section
from cutover.ui.old_tests import DeleteControls, cycles, in_progress, old_tests
from cutover.ui.viewer import viewer_sidebar

REPLY_KINDS = ["DONE", "BLOCKED", "UNAVAILABLE", "(free text only)"]

settings = get_settings()
engine = get_engine()
clock = SimulatedClock(engine, settings.tz)
is_mock = settings.mail_provider == "mock"
TZ = settings.timezone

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


CURRENT, OLDS, DELETED = cycles(engine)

# --- whose mailbox (not a heading: the two sections below are the page) -----------------------------

with Session(engine) as s:
    recipients = set(s.scalars(select(Message.to_addr).where(Message.direction == "out")))
    people = set(s.scalars(select(Person.email)))
    assignees = set(s.scalars(select(Task.primary_email).where(Task.primary_email.is_not(None))))
    task_names = dict(s.execute(select(Task.task_id, Task.name)).all())
options = sorted({e for e in recipients | people | assignees | set(settings.allowlist_emails) if e})
if principal.role != Role.CUTOVER_MANAGER:  # nobody else may read other people's mail
    options = [ME] if ME else []
person: str | None = None
if options:
    person = st.selectbox("Person", options, key="inbox_person")
else:
    st.info("Nobody to show yet: import a plan with Primary Email addresses (or a People sheet)."
            if principal.role == Role.CUTOVER_MANAGER else
            "Mailboxes are personal: view as an Assignee to see your own, or as the Cutover Manager.")


def _mail(cycle_id: int) -> list[Message]:
    """The selected person's emails of ONE cycle (none without a person)."""
    if not person:
        return []
    with Session(engine) as s:
        return list(s.scalars(select(Message).where(Message.cycle_id == cycle_id,
                                                    or_(Message.to_addr == person, Message.from_addr == person))
                              .order_by(Message.id.desc())))


# --- Interpretation ------------------------------------------------------------------------------


def _load_interpretations(cycle_id: int) -> list[Interpretation]:
    with Session(engine) as s:
        rows = list(s.scalars(select(Interpretation).where(Interpretation.cycle_id == cycle_id)
                              .order_by(Interpretation.id.desc()).limit(200)))
    if not principal.sees_everything:
        rows = [i for i in rows if i.task_id in VISIBLE or (ME and (i.sender or "").lower() == ME)]
    return rows


def _interpretations(rows: list[Interpretation]) -> None:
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


def _process_replies_button() -> None:
    if not WRITE:
        locked_note("Process replies now")
        return
    if st.button("Process replies now", key="run_replies"):
        try:
            rr = handlers.run_now(engine, make_mail_provider(settings, engine, clock), make_llm_client(settings),
                                  settings, clock, make_plan_source(settings), actor=ACTOR)
        except ValueError as exc:
            _flash("warning", f"Replies not processed: {exc}")
        if rr.paused:
            _flash("warning", "Global pause is on: replies were not processed.")
        done = ", ".join(f"{t or '(no task)'} → {a}" for t, a in rr.processed) or "nothing new"
        extra = f"; plan update failed for {', '.join(rr.plan_errors)}" if rr.plan_errors else ""
        _flash("success", f"Replies processed: {done} (LLM calls: {rr.llm_calls}){extra}")


def _replies_and_reply_form() -> None:
    """The selected person's replies in the test in progress, and the reply simulator (in progress ONLY)."""
    if not person:
        return
    mails = _mail(CURRENT.id)
    replies = [m for m in mails if m.direction == "in"]
    received = [m for m in mails if m.direction == "out"]
    st.markdown(f"**Replies from {md_escape(person)}** ({len(replies)})")
    if replies:
        with Session(engine) as s:
            interp = {i.message_id: i for i in s.scalars(select(Interpretation).where(
                Interpretation.message_id.in_([m.message_id for m in replies])))}
        st.dataframe(pd.DataFrame([{
            "When (sim)": local(m.sim_utc), "Task": m.task_id, "Subject": m.subject, "Body": m.body,
            "Intent": interp[m.message_id].intent if m.message_id in interp else None,
            "Decision": interp[m.message_id].decision if m.message_id in interp else "(not processed yet)",
        } for m in replies]), hide_index=True, width="stretch")
    if not WRITE:
        locked_note("Reply as this person (simulation)")
        return
    st.markdown("**Reply as this person**")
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
            msg = simulate_reply(engine, clock, task_id, person, body)  # stored in the test in progress
            _flash("success", f"Reply stored for {msg.task_id}: {msg.subject}")
        except ValueError as exc:
            _flash("warning", f"Not stored: {exc}")


with section("Interpretation", "How the agent read each reply: the LLM fills intent and summary, fixed rules "
             "decide; doubtful replies go On Hold - Manager", key="sec_inbox_interpretation",
             icon=":material/psychology:"):
    in_progress(CURRENT, _load_interpretations(CURRENT.id), TZ, _interpretations, before=_process_replies_button)
    _replies_and_reply_form()
    old_tests(OLDS, _load_interpretations, _interpretations, TZ, key="inbox_interp")


# --- Notification --------------------------------------------------------------------------------


def _load_notifications(cycle_id: int) -> list[Notification]:
    with Session(engine) as s:
        notes = list(s.scalars(select(Notification).where(Notification.cycle_id == cycle_id)
                               .order_by(Notification.id.desc())))
    if not principal.sees_everything:
        notes = [n for n in notes if n.task_id in VISIBLE or (ME and n.recipient == ME)]
    return notes


def _notification_table(notes: list[Notification]) -> None:
    st.dataframe(pd.DataFrame([{
        "Task": n.task_id, "Kind": n.kind, "#": n.sequence, "Recipient": n.recipient, "State": n.state,
        "Reason": n.reason, "Provider": n.provider, "Updated": local(n.updated_utc),
    } for n in notes]), hide_index=True, width="stretch")


def _resend(notes: list[Notification]) -> None:
    """Resend reserved / failed notifications: the test in progress ONLY (old tests are never resent)."""
    for n in (n for n in notes if WRITE and n.state in RESENDABLE):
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


def _current_notifications(notes: list[Notification]) -> None:
    _resend(notes)
    _notification_table(notes)


def _run_notifier_button() -> None:
    if not WRITE:
        locked_note("Run notifier now")
        return
    st.caption(f"The agent emails ready tasks automatically every {settings.poll_interval_seconds}s. "
               "Run it now with the same rules (pause, allow-list, one email per task).")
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


def _emails_to_person() -> None:
    """The selected person's emails in the test in progress: a table, and one body to read as plain text."""
    if not person:
        return
    received = [m for m in _mail(CURRENT.id) if m.direction == "out"]
    st.markdown(f"**Emails to {md_escape(person)}** ({len(received)})")
    if not received:
        st.caption("No emails sent to this person in the test in progress.")
        return
    st.dataframe(pd.DataFrame([{"When (sim)": local(m.sim_utc), "Task": m.task_id, "Subject": m.subject,
                                "Dry run": m.dry_run} for m in received]), hide_index=True, width="stretch")
    pick = st.selectbox("Read email", range(len(received)), key="inbox_read",
                        format_func=lambda i: f"{local(received[i].sim_utc)} · {received[i].task_id or '-'}")
    m = received[pick]
    st.caption(f"From {m.from_addr} · provider {m.provider} · id {m.message_id}"
               + (" · DRY RUN (not delivered)" if m.dry_run else ""))
    st.text(f"Subject: {m.subject}\n\n{m.body}")  # plain text: never markdown/HTML


def _old_notifications(cycle_id: int) -> list:
    """An old cycle's notifications plus its emails (all for the Cutover Manager, else only the viewer's)."""
    with Session(engine) as s:
        q = select(Message).where(Message.cycle_id == cycle_id).order_by(Message.id.desc()).limit(500)
        if principal.role != Role.CUTOVER_MANAGER:
            q = q.where(or_(Message.to_addr == ME, Message.from_addr == ME)) if ME else q.where(false())
        mails = list(s.scalars(q))
    return [*_load_notifications(cycle_id), *mails]


def _old_notification_view(items: list) -> None:
    """Read-only: no Resend, no reply, no run button."""
    notes = [x for x in items if isinstance(x, Notification)]
    mails = [x for x in items if isinstance(x, Message)]
    if notes:
        _notification_table(notes)
    if mails:
        st.caption(f"Emails of this test ({len(mails)})")
        st.dataframe(pd.DataFrame([{
            "When (sim)": local(m.sim_utc), "Direction": m.direction, "From": m.from_addr, "To": m.to_addr,
            "Task": m.task_id, "Subject": m.subject, "Body": m.body, "Dry run": m.dry_run,
        } for m in mails]), hide_index=True, width="stretch")


DELETE = DeleteControls(engine, settings, clock, actor=ACTOR, unlocked=WRITE, prefix="inbox", flash=_flash)

with section("Notification", "Every email the agent decided to send (sent, dry run, skipped, failed) and the "
             "emails each person received", key="sec_inbox_notification", icon=":material/mail:"):
    in_progress(CURRENT, _load_notifications(CURRENT.id), TZ, _current_notifications, before=_run_notifier_button)
    _emails_to_person()
    old_tests(OLDS, _old_notifications, _old_notification_view, TZ, key="inbox_notif")
    DELETE.render(OLDS, DELETED)
