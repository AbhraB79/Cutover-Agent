"""Chat (FR-10 leadership status, FR-12 'what is ready for me', FR-13 via chat).

The model answers through read-only tools scoped to the viewer chosen in the
sidebar (engine.chat). Answers are shown with markdown escaped: they are built from
plan and email text, which is untrusted. History lives only in this browser session
and is kept per viewer; the database stores one audit event per question, no text.

Phase 12 (change request): one conversation for every role, the whole history each turn.
Charts and tables are drawn from tool results by code (engine.chat ToolBox), with a table view
under every chart. Yes / No buttons only SEND "yes" / "no" as an ordinary message.

Phase 17 (perceived streaming, option A): while the agent works, a status box shows fixed labels for the
steps code reports (ui/chat_progress.py; never model text) and is cleared when the answer appears. The
answer reaches the page only after the precision guard, and only a verified answer is revealed
(st.write_stream, whole tokens, <= 1.5 s), once, in the run that produced it: every rerun draws history
statically. "Could not verify" / fallback messages, tables, charts and buttons appear whole.
"""

from __future__ import annotations

import pandas as pd
import streamlit as st

from cutover.adapters import llm as llm_mod
from cutover.clock import SimulatedClock
from cutover.config import get_settings
from cutover.engine.access import Role
from cutover.engine.chat import answer_question, record_chat_audit
from cutover.ui import charts, chat_progress
from cutover.ui.chat_table import column_widths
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


SHORTCUT = "chat_shortcut"  # a Yes / No click, sent as the next ordinary message


def _theme() -> str | None:
    try:
        return st.context.theme.type
    except AttributeError:  # older Streamlit: assume light
        return None


def _show(item: dict, idx: int, last: bool) -> None:
    """A message from history: always static (never re-animated on a rerun)."""
    with st.chat_message("user"):
        st.markdown(md_escape(item["q"]))
    with st.chat_message("assistant"):
        _answer(item, idx, last)


def _answer(item: dict, idx: int, last: bool, *, animate: bool = False) -> None:
    """Text first (revealed only when animate: a verified answer in the run that produced it), then
    charts, tables, buttons and captions, whole."""
    if animate:
        st.write_stream(chat_progress.reveal(md_escape(item["a"])))
    else:
        st.markdown(md_escape(item["a"]))
    for c in item.get("charts", []):  # values copied by code from a tool result
        st.plotly_chart(charts.chat_chart(c, _theme()), key=f"chat_chart_{idx}_{c['chart_id']}",
                        config={"displayModeBar": False})
        st.dataframe(pd.DataFrame(charts.chat_chart_table(c)), hide_index=True, width="stretch")
    for t in item.get("tables", []):  # a dataframe, not markdown: task names are untrusted plan text
        widths = column_widths(t["columns"], t["rows"])  # every value in full; wider tables scroll sideways
        config = {c: st.column_config.Column(c, width=w) for c, w in widths.items()}
        st.dataframe(pd.DataFrame(t["rows"], columns=t["columns"]), hide_index=True, width="stretch",
                     column_config=config)
        if t.get("footer"):  # built by code (engine.chat.list_footer): every table has one
            st.caption(t["footer"])
        elif t.get("total") is not None and t["total"] > len(t["rows"]):  # answers from before this fix
            st.caption(f"Showing {len(t['rows'])} of {t['total']}. Ask for more to see the rest.")
    if last and item.get("offers_choice"):
        c1, c2, _ = st.columns([1, 1, 6])
        for col, word in ((c1, "Yes"), (c2, "No")):
            if col.button(word, key=f"chat_{word.lower()}_{idx}"):
                st.session_state[SHORTCUT] = word.lower()  # sent as an ordinary message
                st.rerun()
    if item.get("task_ids"):
        st.caption("Tasks referenced: " + md_escape(", ".join(item["task_ids"])))
    for note in item.get("notes", []):
        st.caption(f"⚠ Not fully verified: {md_escape(note)}")


def _ask(question: str) -> None:
    """The new question: live status lines while the agent works, then the answer (revealed only if
    verified), then it joins the history."""
    with st.chat_message("user"):
        st.markdown(md_escape(question))
    with st.chat_message("assistant"):
        slot = st.empty()
        box = slot.status(chat_progress.STEP_LABELS[chat_progress.STEP_START], expanded=True)

        def show(lines: list[str]) -> None:  # fixed labels only (chat_progress.STEP_LABELS)
            box.update(label=lines[-1])
            box.caption(lines[-1])

        result = answer_question(question, principal, ro_engine=get_readonly_engine(),
                                 llm=llm_mod.make_chat_llm(settings), settings=settings, clock=clock,
                                 history=[(h["q"], h["a"]) for h in history],
                                 list_cursor=history[-1].get("cursor") if history else None,
                                 on_step=chat_progress.StatusLines(show))
        slot.empty()  # status lines go when the answer appears
        record_chat_audit(engine, principal, result, clock, actor=ACTOR)
        item = {"q": question, "a": result.answer, "task_ids": result.task_ids, "notes": result.notes,
                "charts": result.charts, "tables": result.tables, "offers_choice": result.offers_choice,
                "cursor": result.list_cursor}  # the last task list's position, for "next 10" next time
        history.append(item)
        verified = result.verification in ("passed", "corrected") and result.error is None
        _answer(item, len(history) - 1, last=True, animate=verified)


question = st.chat_input("Ask about the cutover…") or st.session_state.pop(SHORTCUT, None)
for i, item in enumerate(history):  # static; while a new question runs, the old last one has no Yes / No
    _show(item, i, last=i == len(history) - 1 and not question)
if question:
    _ask(question)

if history and st.button("Clear conversation", key="chat_clear"):
    st.session_state[hist_key] = []
    st.rerun()
