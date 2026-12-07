"""Chat (FR-10 leadership status, FR-12 'what is ready for me', FR-13 via chat).

The model answers through read-only tools scoped to the viewer chosen in the
sidebar (engine.chat). Answers are shown with markdown escaped: they are built from
plan and email text, which is untrusted. History lives only in this browser session
and is kept per viewer; the database stores one audit event per question, no text.

Phase 12: for Leadership and the Cutover Manager, an overdue / schedule question gets the
code-built brief (engine.leader_brief). Leadership is then asked "Would you like the list?"
(Yes / No buttons, or typing yes / no); the Cutover Manager sees the list at once.
"""

from __future__ import annotations

import streamlit as st

from cutover.adapters import llm as llm_mod
from cutover.clock import SimulatedClock
from cutover.config import get_settings
from cutover.engine.access import Role
from cutover.engine.chat import ChatResult, answer_question, record_chat_audit
from cutover.engine.leader_brief import PAGE, BriefRow, table, try_brief, yes_no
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


def _pending_offer() -> dict | None:
    """The last answer, if it is a brief that asked "Would you like the list?" and is unanswered."""
    last = history[-1] if history else None
    return last if last and last.get("offer") and not last.get("answered") else None


def _choose(yes: bool, label: str) -> None:
    """Yes / No to the offer: decided by code, no LLM call. One audit event like any question."""
    item = _pending_offer()
    if item is None:
        return
    item["answered"] = True
    rows = item.get("rows", [])
    if yes:
        history.append({"q": label, "a": f"Overdue tasks, worst first: {len(rows)} "
                                         f"(as of {item.get('as_of', '')}).", "rows": rows, "shown": PAGE})
    else:
        history.append({"q": label, "a": "OK. Ask again any time."})
    record_chat_audit(engine, principal, ChatResult(answer="", tools_used=["leader_brief_list" if yes else
                                                                           "leader_brief_declined"]),
                      clock, actor=ACTOR)


def _show(item: dict, idx: int) -> None:
    with st.chat_message("user"):
        st.markdown(md_escape(item["q"]))
    with st.chat_message("assistant"):
        st.markdown(md_escape(item["a"]))
        if item.get("shown"):
            rows = [BriefRow(**r) for r in item.get("rows", [])]
            # a dataframe, not markdown: task names are untrusted plan text
            st.dataframe(table(rows, item["shown"]), hide_index=True, width="stretch")
            if item["shown"] < len(rows):
                if st.button(f"Show more ({len(rows) - item['shown']} left)", key=f"chat_more_{idx}"):
                    item["shown"] += PAGE
                    st.rerun()
        if item.get("offer") and not item.get("answered"):
            c1, c2, _ = st.columns([1, 1, 6])
            if c1.button("Yes", key=f"chat_yes_{idx}"):
                _choose(True, "Yes")
                st.rerun()
            if c2.button("No", key=f"chat_no_{idx}"):
                _choose(False, "No")
                st.rerun()
        if item.get("task_ids"):
            st.caption("Tasks referenced: " + md_escape(", ".join(item["task_ids"])))
        for note in item.get("notes", []):
            st.caption(f"⚠ Not fully verified: {md_escape(note)}")


def _ask(question: str) -> dict:
    """Brief (code-built) when it applies, else the normal tool-using chat."""
    brief, topic = try_brief(question, principal, ro_engine=get_readonly_engine(),
                             classifier=llm_mod.make_topic_classifier(settings), settings=settings, clock=clock)
    tokens = {"input_tokens": (topic.input_tokens or 0) if topic else 0,
              "output_tokens": (topic.output_tokens or 0) if topic else 0}
    if brief is not None:
        record_chat_audit(engine, principal, ChatResult(answer=brief.text, tools_used=["topic_check", "leader_brief"],
                                                        rounds=1, **tokens), clock, actor=ACTOR)
        rows = [vars(r) for r in brief.rows]
        return {"q": question, "a": brief.text, "rows": rows, "offer": brief.offer,
                "shown": PAGE if brief.show_now and rows else 0,
                "as_of": brief.as_of.strftime("%H:%M") if brief.as_of else ""}
    result = answer_question(question, principal, ro_engine=get_readonly_engine(),
                             llm=llm_mod.make_chat_llm(settings), settings=settings, clock=clock,
                             history=[(h["q"], h["a"]) for h in history])
    if topic is not None:  # the classifier ran first: count its call too
        result.tools_used.insert(0, "topic_check")
        result.rounds += 1
        result.input_tokens += tokens["input_tokens"]
        result.output_tokens += tokens["output_tokens"]
    record_chat_audit(engine, principal, result, clock, actor=ACTOR)
    return {"q": question, "a": result.answer, "task_ids": result.task_ids, "notes": result.notes}


question = st.chat_input("Ask about the cutover…")
if question and _pending_offer() is not None and (choice := yes_no(question)) is not None:
    _choose(choice, question)  # a typed yes / no answers the offer; anything else is a new question
elif question:
    with st.spinner("Looking it up…"):
        history.append(_ask(question))

for i, item in enumerate(history):
    _show(item, i)

if history and st.button("Clear conversation", key="chat_clear"):
    st.session_state[hist_key] = []
    st.rerun()
