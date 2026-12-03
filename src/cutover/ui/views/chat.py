"""Chat (FR-10 leadership status, FR-12 'what is ready for me', FR-13 via chat).

The model answers through read-only tools scoped to the viewer chosen in the
sidebar (engine.chat). Answers are shown with markdown escaped: they are built from
plan and email text, which is untrusted. History lives only in this browser session
and is kept per viewer; the database stores one audit event per question, no text.
"""

from __future__ import annotations

import streamlit as st

from cutover.adapters import llm as llm_mod
from cutover.clock import SimulatedClock
from cutover.config import get_settings
from cutover.engine.access import Role
from cutover.engine.chat import answer_question, record_chat_audit
from cutover.ui.common import get_engine, get_readonly_engine, md_escape
from cutover.ui.viewer import viewer_sidebar

ACTOR = "ui"
EXAMPLES = {
    Role.ASSIGNEE: "What should I work on now?",
    Role.WORKSTREAM_LEAD: "Which tasks in my stream are blocked or overdue?",
    Role.CUTOVER_MANAGER: "Which tasks are on hold and why?",
    Role.LEADERSHIP: "Will the cutover finish on time, and what is on the critical path?",
}

settings = get_settings()
engine = get_engine()
clock = SimulatedClock(engine, settings.tz)

st.title("Chat")
principal = viewer_sidebar()
if principal is None:
    st.info("Pick a valid viewer in the sidebar.")
    st.stop()

st.caption(f"Answering as **{md_escape(principal.label)}**. Read-only: the assistant cannot change a status or "
           f"send an email. Try: “{EXAMPLES[principal.role]}”")
if not settings.anthropic_api_key.get_secret_value():
    st.warning("ANTHROPIC_API_KEY is not set: questions will get the fallback answer.")

hist_key = f"chat_history::{principal.label}"  # per viewer: no history leaks across a role switch
history: list[dict] = st.session_state.setdefault(hist_key, [])


def _show(item: dict) -> None:
    with st.chat_message("user"):
        st.markdown(md_escape(item["q"]))
    with st.chat_message("assistant"):
        st.markdown(md_escape(item["a"]))
        if item.get("task_ids"):
            st.caption("Tasks referenced: " + md_escape(", ".join(item["task_ids"])))
        for note in item.get("notes", []):
            st.caption(f"⚠ Not fully verified: {md_escape(note)}")


for item in history:
    _show(item)

question = st.chat_input("Ask about the cutover…")
if question:
    with st.spinner("Looking it up…"):
        result = answer_question(question, principal, ro_engine=get_readonly_engine(),
                                 llm=llm_mod.make_chat_llm(settings), settings=settings, clock=clock,
                                 history=[(h["q"], h["a"]) for h in history])
    record_chat_audit(engine, principal, result, clock, actor=ACTOR)
    item = {"q": question, "a": result.answer, "task_ids": result.task_ids, "notes": result.notes}
    history.append(item)
    _show(item)

if history and st.button("Clear conversation", key="chat_clear"):
    st.session_state[hist_key] = []
    st.rerun()
