"""Simulated Teams (FR-14, mock ChatProvider): the overdue group chats the agent opened.

Read-only. What a viewer sees is decided in code (engine.queries.visible_chats): the
Cutover Manager and Leadership see every chat and the agent's decisions (skipped
members and why); others see chats about tasks in their scope or chats they are a
member of. Message text is untrusted plan data: shown as plain text only.

Phase 11 test cycles: one "Notification" expander with the test in progress first, then every
old test with its date; old tests can be deleted here (mock providers, unlocked Cutover Manager,
typed DELETE; the agent executes it).
"""

from __future__ import annotations

import pandas as pd
import streamlit as st
from sqlalchemy.orm import Session

from cutover.adapters.chat_factory import make_chat_provider
from cutover.clock import SimulatedClock
from cutover.config import get_settings
from cutover.engine.overdue_chat import process_overdue_chats
from cutover.engine.queries import chat_posts, visible_chats
from cutover.ui.common import get_engine, get_readonly_engine, md_escape
from cutover.ui.guard import actor, can_write, locked_note
from cutover.ui.old_tests import DeleteControls, current_header, cycles, old_header
from cutover.ui.viewer import viewer_sidebar

settings = get_settings()
engine = get_engine()
clock = SimulatedClock(engine, settings.tz)
tz = settings.tz

st.title("Simulated Teams")
principal = viewer_sidebar()
if principal is None:
    st.info("Pick a valid viewer in the sidebar.")
    st.stop()

st.caption(f"Viewing as **{md_escape(principal.label)}** · CHAT_PROVIDER={settings.chat_provider} (mock: nothing "
           f"leaves this machine) · a group chat opens once per task and follow-up episode when a task is more than "
           f"{settings.teams_chat_overdue_min} min overdue (FR-14).")

WRITE = can_write(principal)
if "teams_flash" in st.session_state:
    kind, msg = st.session_state.pop("teams_flash")
    getattr(st, kind)(msg)


def _flash(kind: str, msg: str) -> None:
    st.session_state["teams_flash"] = (kind, msg)
    st.rerun()


if not WRITE:
    locked_note("Run overdue chats now")
elif st.button("Run overdue chats now", key="run_chats"):
    try:
        rep = process_overdue_chats(engine, make_chat_provider(settings, engine, clock), settings, clock)
    except ValueError as exc:
        st.warning(f"Not run: {exc}")
    else:
        if rep.paused:
            st.warning("Global pause is on: no chats were opened.")
        else:
            st.success(f"Opened {len(rep.posted)} chat(s)" + (f": {', '.join(rep.posted)}" if rep.posted else "")
                       + (f"; skipped {len(rep.skipped)}" if rep.skipped else "")
                       + ("; hourly cap reached: agent auto-paused" if rep.auto_paused else ""))


def _fmt(dt) -> str:  # noqa: ANN001
    return dt.astimezone(tz).strftime("%Y-%m-%d %H:%M") if dt else ""


CURRENT, OLDS, DELETED = cycles(engine)
DELETE = DeleteControls(engine, settings, clock, actor=actor(principal), unlocked=WRITE, prefix="teams", flash=_flash)


def _chats(cycle_id: int) -> None:
    with Session(get_readonly_engine()) as s:
        chats = visible_chats(s, principal, tz, cycle_id)
        decisions = chat_posts(s, principal, tz, cycle_id)
    if not chats:
        st.caption("No overdue chats in your view in this test.")
    for c in chats:
        with st.container(border=True):  # expanders cannot be nested inside the Notification expander
            st.markdown(f"**{_fmt(c.created)} · {md_escape(c.topic)}**")  # topic = plan text, escaped
            st.text(f"Task: {c.task_id or '-'}\nMembers: {', '.join(c.members)}")
            for when, body in c.messages:
                st.caption(f"SAP Cutover Agent · {_fmt(when)}")
                st.text(body)  # plain text: never rendered as markdown/HTML
    if principal.sees_everything:
        st.markdown("**Agent decisions (all tasks)**")
        if decisions:
            st.dataframe(pd.DataFrame([{
                "When": _fmt(d.when), "Task ID": d.task_id, "Episode": d.episode, "State": d.state,
                "Members": ", ".join(d.members), "Left out": "; ".join(f"{m}: {r}" for m, r in d.excluded.items()),
                "Reason": d.reason or "",
            } for d in decisions]), hide_index=True, width="stretch")
        else:
            st.caption("No overdue chat decisions in this test.")


with st.expander("Notification"):
    st.caption("The overdue group chats (FR-14) the agent opened, per test: who was asked in, what was posted, "
               "and (Cutover Manager / Leadership) who was left out and why.")
    current_header(CURRENT, settings.timezone)
    _chats(CURRENT.id)
    if OLDS:
        DELETE.confirm_box()
    for c in OLDS:
        old_header(c, settings.timezone)
        _chats(c.id)
        DELETE.button(c)
    DELETE.all_button(OLDS)
    if OLDS and DELETE.refusal:
        st.caption(f"Old tests cannot be deleted here: {DELETE.refusal}")
    if DELETED:
        st.caption(f"{DELETED} old test(s) deleted (their audit events are kept in the Audit log).")
