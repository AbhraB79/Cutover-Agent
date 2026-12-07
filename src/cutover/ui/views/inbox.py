"""Simulated Inbox (mock mail), Cutover Manager only.

Simulation testing is done by the cutover management team only: the navigation lists this page
for the Cutover Manager alone (ui/nav.py), and the page itself calls viewer.require_role before
reading anything, so a typed URL shows "Access denied" and nothing else. Being the Cutover
Manager viewer already needs the admin password (Phase 10b), so every control here is unlocked.

Three collapsed sections, top to bottom (plus a one-line description and the recipient filter,
default "All recipients"):
  1. Reply as this person: the reply simulator (stored like a real IMAP reply with the [CUT:<ID>]
     tag), "Process replies now" and, under the form, how the agent read each reply
     (interpretations) - the test in progress ONLY.
  2. In-progress test notifications (cycle, start, count in the header): every email of the
     current cycle, newest first, one expander each, then the notification states with Resend.
  3. Old test notifications: "Delete all old-test notifications permanently" at the top, then the
     emails and interpretations of finished cycles per cycle. Read-only.
Rows are always loaded by cycle_id: no old email can reach section 2. Replies and the reply
processor only ever see the test in progress (the mock mailbox fetches and threads per cycle).

Email bodies, subjects and reply text are untrusted: plain text only (st.text / dataframe cells,
escaped labels).
"""

from __future__ import annotations

import pandas as pd
import streamlit as st
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from cutover.adapters.llm import make_llm_client
from cutover.adapters.mail_factory import make_mail_provider
from cutover.adapters.mail_mock import simulate_reply
from cutover.adapters.plan_excel import make_plan_source
from cutover.clock import SimulatedClock
from cutover.config import get_settings
from cutover.db import Interpretation, Message, Notification, Person, Task
from cutover.engine import handlers
from cutover.engine.access import Role
from cutover.engine.notifier import RESENDABLE, resend_notification, run_now
from cutover.ui.common import get_engine, local, md_escape
from cutover.ui.guard import actor, can_write
from cutover.ui.layout import section
from cutover.ui.old_tests import DeleteControls, current_description, cycles, old_tests
from cutover.ui.viewer import require_role, viewer_sidebar

REPLY_KINDS = ["DONE", "BLOCKED", "UNAVAILABLE", "(free text only)"]
ALL = "All recipients"

settings = get_settings()
engine = get_engine()
clock = SimulatedClock(engine, settings.tz)
is_mock = settings.mail_provider == "mock"
TZ = settings.timezone

st.title("Simulated Inbox")
principal = require_role(viewer_sidebar(), Role.CUTOVER_MANAGER, page="Simulated Inbox")  # before ANY data
WRITE = can_write(principal)  # the Cutover Manager viewer is unlocked by construction; kept as a second check
ACTOR = actor(principal)
if "inbox_flash" in st.session_state:
    kind, msg = st.session_state.pop("inbox_flash")
    getattr(st, kind)(msg)
if not is_mock:
    st.warning(f"MAIL_PROVIDER is '{settings.mail_provider}': simulated replies are disabled.")
st.caption("Simulation testing: reply as an assignee, see what the agent sent in the test in progress, "
           "and keep or delete the emails of old tests.")


def _flash(kind: str, msg: str) -> None:
    st.session_state["inbox_flash"] = (kind, msg)
    st.rerun()


CURRENT, OLDS, DELETED = cycles(engine)
with Session(engine) as s:
    addresses = set(s.scalars(select(Message.to_addr).where(Message.direction == "out")))
    addresses |= set(s.scalars(select(Person.email)))
    addresses |= set(s.scalars(select(Task.primary_email).where(Task.primary_email.is_not(None))))
    task_names = dict(s.execute(select(Task.task_id, Task.name)).all())
PEOPLE = sorted({e for e in addresses | set(settings.allowlist_emails) if e})
pick = st.selectbox("Recipient", [ALL, *PEOPLE], key="inbox_person",
                    help="Optional filter for all three sections. Default: every recipient.")
WHO = None if pick == ALL else pick


# --- loaders: ONE cycle each, optionally one recipient --------------------------------------------


def _emails(cycle_id: int) -> list[Message]:
    q = select(Message).where(Message.cycle_id == cycle_id)
    if WHO:
        q = q.where(or_(Message.to_addr == WHO, Message.from_addr == WHO))
    with Session(engine) as s:
        return list(s.scalars(q.order_by(Message.id.desc()).limit(500)))


def _interpretations(cycle_id: int) -> list[Interpretation]:
    q = select(Interpretation).where(Interpretation.cycle_id == cycle_id, Interpretation.channel == "email")
    if WHO:
        q = q.where(Interpretation.sender == WHO)
    with Session(engine) as s:
        return list(s.scalars(q.order_by(Interpretation.id.desc()).limit(200)))


def _notifications(cycle_id: int) -> list[Notification]:
    q = select(Notification).where(Notification.cycle_id == cycle_id)
    if WHO:
        q = q.where(Notification.recipient == WHO)
    with Session(engine) as s:
        return list(s.scalars(q.order_by(Notification.id.desc())))


def _interpretation_table(rows: list[Interpretation]) -> None:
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


# --- 1. Reply as this person (test in progress only) --------------------------------------------------


def _reply_form() -> None:
    if not PEOPLE:
        st.caption("Nobody to reply as yet: import a plan with Primary Email addresses (or a People sheet).")
        return
    emailed = list(dict.fromkeys(m.task_id for m in _emails(CURRENT.id) if m.direction == "out" and m.task_id))
    tasks = emailed + sorted(t for t in task_names if t not in emailed)
    with st.form("reply_form", clear_on_submit=True):
        r0, r1, r2 = st.columns([3, 3, 2])
        sender = r0.selectbox("Reply as", PEOPLE, index=PEOPLE.index(WHO) if WHO in PEOPLE else 0, key="reply_from")
        task_id = r1.selectbox("Task", tasks, key="reply_task",
                               format_func=lambda t: f"{t} — {task_names.get(t, '')}"
                               + ("" if t in emailed else "  (not emailed in this test)"))
        kind = r2.selectbox("Reply", REPLY_KINDS, key="reply_kind")
        text = st.text_area("Message", key="reply_text", placeholder="e.g. BLOCKED: interface IF-12 not responding")
        submitted = st.form_submit_button("Send reply", disabled=not (is_mock and WRITE))
    if submitted:
        body = text.strip() if kind == REPLY_KINDS[-1] else f"{kind}\n\n{text.strip()}".strip()
        try:
            msg = simulate_reply(engine, clock, task_id, sender, body)  # stored in the test in progress
            _flash("success", f"Reply stored for {msg.task_id}: {msg.subject}")
        except ValueError as exc:
            _flash("warning", f"Not stored: {exc}")


def _process_replies_button() -> None:
    if WRITE and st.button("Process replies now", key="run_replies"):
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


with section("Reply as this person", "Reply as an assignee in the test in progress, process replies, and see how "
             "the agent read them", key="sec_inbox_reply", icon=":material/reply:"):
    _reply_form()
    _process_replies_button()
    st.markdown("**Interpretation** · how the agent read each reply in the test in progress (the LLM fills "
                "intent and summary; fixed rules decide)")
    current_interps = _interpretations(CURRENT.id)
    if current_interps:
        _interpretation_table(current_interps)
    else:
        st.caption("No replies in the test in progress yet.")


# --- 2. In-progress test notifications ----------------------------------------------------------------


def _run_notifier_button() -> None:
    if not (WRITE and st.button("Run notifier now", key="run_notifier")):
        return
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


def _resend(notes: list[Notification]) -> None:
    """Resend reserved / failed notifications: the test in progress ONLY (old tests are never resent)."""
    for n in (n for n in notes if WRITE and n.state in RESENDABLE):
        why = ("the agent stopped in the middle of sending; the email may or may not have been delivered. "
               "Check with the assignee before resending." if n.state == "reserved" else f"sending failed: {n.reason}")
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


def _email_label(m: Message) -> str:
    """Date, direction, address and the (escaped, untrusted) subject."""
    arrow = f"→ {m.to_addr}" if m.direction == "out" else f"← {m.from_addr}"
    flag = " · DRY RUN (not delivered)" if m.dry_run else ""
    return md_escape(f"{local(m.sim_utc)} · {arrow} · {m.subject}{flag}")


current_emails = _emails(CURRENT.id)
with section("In-progress test notifications", current_description(CURRENT, len(current_emails), TZ),
             key="sec_inbox_current", icon=":material/mail:"):
    _run_notifier_button()
    if current_emails:
        for m in current_emails:  # newest first; the CURRENT cycle only
            with st.expander(_email_label(m), expanded=False, key=f"inbox_mail_{m.id}"):
                st.caption(f"From {m.from_addr} · to {m.to_addr} · provider {m.provider} · id {m.message_id}")
                st.text(m.body)  # plain text: never markdown/HTML
    else:
        st.caption("No emails in the test in progress yet.")
    notes = _notifications(CURRENT.id)
    st.markdown(f"**Notification states** ({len(notes)})")
    if notes:
        _resend(notes)
        st.dataframe(pd.DataFrame([{
            "Task": n.task_id, "Kind": n.kind, "Recipient": n.recipient, "State": n.state, "Reason": n.reason,
            "Updated": local(n.updated_utc),
        } for n in notes]), hide_index=True, width="stretch")
    else:
        st.caption("No notifications in the test in progress yet.")


# --- 3. Old test notifications (read-only) ------------------------------------------------------------


def _old(cycle_id: int) -> list:
    return [*_emails(cycle_id), *_interpretations(cycle_id)]


def _old_view(items: list) -> None:
    mails = [x for x in items if isinstance(x, Message)]
    interps = [x for x in items if isinstance(x, Interpretation)]
    st.caption(f"Emails ({len(mails)})")
    if mails:
        st.dataframe(pd.DataFrame([{
            "When (sim)": local(m.sim_utc), "Direction": m.direction, "From": m.from_addr, "To": m.to_addr,
            "Task": m.task_id, "Subject": m.subject, "Body": m.body, "Dry run": m.dry_run,
        } for m in mails]), hide_index=True, width="stretch")
    st.caption(f"Interpretations ({len(interps)})")
    if interps:
        _interpretation_table(interps)


DELETE = DeleteControls(engine, settings, clock, actor=ACTOR, unlocked=WRITE, prefix="inbox",
                        label="Delete all old-test notifications permanently", flash=_flash)
with section("Old test notifications", "Emails and interpretations of finished test cycles, per cycle "
             "(read-only)", key="sec_inbox_old", count=len(OLDS), icon=":material/history:"):
    DELETE.render(OLDS, DELETED)
    old_tests(OLDS, _old, _old_view, TZ, key="inbox_old",
              count=lambda items: sum(isinstance(x, Message) for x in items))
