"""Simulated Teams (FR-14, mock ChatProvider): the overdue group chats the agent opened.

Read-only. What a viewer sees is decided in code (engine.queries.visible_chats): the
Cutover Manager and Leadership see every chat and the agent's decisions (skipped
members and why); others see chats about tasks in their scope or chats they are a
member of. Message text is untrusted plan data: shown as plain text only.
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
from cutover.ui.guard import can_write, locked_note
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

if not can_write(principal):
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


with Session(get_readonly_engine()) as s:
    chats = visible_chats(s, principal, tz)
    decisions = chat_posts(s, principal, tz)

st.subheader(f"Chats ({len(chats)})")
if not chats:
    st.caption("No overdue chats in your view.")
for c in chats:
    with st.expander(f"{_fmt(c.created)} · {md_escape(c.topic)}", expanded=False):  # topic = plan text
        st.text(f"Task: {c.task_id or '-'}\nMembers: {', '.join(c.members)}")
        for when, body in c.messages:
            st.caption(f"SAP Cutover Agent · {_fmt(when)}")
            st.text(body)  # plain text: never rendered as markdown/HTML

if principal.sees_everything:
    st.subheader("Agent decisions (all tasks)")
    if decisions:
        st.dataframe(pd.DataFrame([{
            "When": _fmt(d.when), "Task ID": d.task_id, "Episode": d.episode, "State": d.state,
            "Members": ", ".join(d.members), "Left out": "; ".join(f"{m}: {r}" for m, r in d.excluded.items()),
            "Reason": d.reason or "",
        } for d in decisions]), hide_index=True, width="stretch")
    else:
        st.caption("No overdue chat decisions yet.")
