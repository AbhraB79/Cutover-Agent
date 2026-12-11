"""Simulated Teams (FR-14, mock ChatProvider), Cutover Manager only.

Simulation testing is done by the cutover management team only: the navigation lists this page
for the Cutover Manager alone (ui/nav.py), and the page calls viewer.require_role before reading
anything, so a typed URL shows "Access denied" and nothing else.

Three collapsed sections, top to bottom:
  1. Chat actions and agent decisions: "Reply as this person" (Teams replies: task limited to
     tasks with a chat thread, person limited to the people the agent asked into that thread),
     "Process replies now", how the agent read each Teams reply (decision and reason), "Run
     overdue chats now" and the agent's decision per chat - all for the test in progress.
     Teams replies go through the SAME reply pipeline as email (engine.handlers.handle_reply).
  2. In-progress test chats (cycle, start, count in the header): the current cycle's chats GROUPED
     BY TASK ID, one collapsed expander per task (task ID, name, message count, latest message;
     newest activity first), the thread oldest first when opened. A search box filters by task ID
     or name.
  3. Old test chats: "Delete all old-test chats permanently" at the top, then per finished cycle
     the same per-task grouping and that cycle's agent decisions. Read-only.
Message text (plan data and people's replies) is untrusted: plain text only (st.text, escaped labels).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

import pandas as pd
import streamlit as st
from sqlalchemy import select
from sqlalchemy.orm import Session

from cutover.adapters.chat_factory import make_chat_provider
from cutover.adapters.chat_mock import simulate_chat_reply
from cutover.adapters.llm import make_llm_client
from cutover.adapters.mail_factory import make_mail_provider
from cutover.clock import SimulatedClock
from cutover.db import Interpretation, Task
from cutover.engine.plan_location import plan_writer  # v0.26: None under SharePoint
from cutover.engine import handlers
from cutover.engine.access import Role
from cutover.engine.overdue_chat import process_overdue_chats
from cutover.engine.queries import ChatPostView, ChatView, chat_posts, visible_chats
from cutover.ui.common import get_engine, get_readonly_engine, local, md_escape, runtime_settings
from cutover.ui.guard import actor, can_write
from cutover.ui.layout import section
from cutover.ui.old_tests import DeleteControls, current_description, cycles, old_tests
from cutover.ui.task_groups import group_by_task
from cutover.ui.viewer import require_role, viewer_sidebar

settings = runtime_settings()
engine = get_engine()
clock = SimulatedClock(engine, settings.tz)
tz = settings.tz
TZ = settings.timezone

st.title("Simulated Teams")
principal = require_role(viewer_sidebar(), Role.CUTOVER_MANAGER, page="Simulated Teams")  # before ANY data
WRITE = can_write(principal)
if "teams_flash" in st.session_state:
    kind, msg = st.session_state.pop("teams_flash")
    getattr(st, kind)(msg)
st.caption(f"Simulation testing · CHAT_PROVIDER={settings.chat_provider} (mock: nothing leaves this machine) · a "
           f"group chat opens once per task and follow-up episode when a task is more than "
           f"{settings.teams_chat_overdue_min} min overdue (FR-14).")


def _flash(kind: str, msg: str) -> None:
    st.session_state["teams_flash"] = (kind, msg)
    st.rerun()


def _fmt(dt) -> str:  # noqa: ANN001
    return dt.astimezone(tz).strftime("%Y-%m-%d %H:%M") if dt else ""


CURRENT, OLDS, DELETED = cycles(engine)
with Session(engine) as s:
    TASK_NAMES = dict(s.execute(select(Task.task_id, Task.name)).all())


# --- grouping by task (pure) ------------------------------------------------------------------------


@dataclass
class TaskThread:
    task_id: str
    name: str
    chats: list[ChatView] = field(default_factory=list)

    @property
    def messages(self) -> list[tuple[datetime, str, str | None]]:
        """Every post of every chat about the task (agent and people), oldest first."""
        return sorted(((when, body, who) for c in self.chats for when, body, who in c.messages), key=lambda x: x[0])

    @property
    def latest(self) -> datetime | None:
        times = [when for when, _, _ in self.messages] or [c.created for c in self.chats]
        return max(times) if times else None


def _chat_latest(c: ChatView) -> datetime:
    return max([when for when, _, _ in c.messages] or [c.created])


def threads(chats: list[ChatView], query: str = "") -> list[TaskThread]:
    """Chats grouped by task ID (ui/task_groups, shared with the Inbox), newest activity first;
    query filters by task ID or name (case-insensitive)."""
    groups = group_by_task(chats, task_of=lambda c: c.task_id or "(no task)", time_of=_chat_latest,
                           names=TASK_NAMES, query=query, order="newest")
    return [TaskThread(g.task_id, g.name, g.items) for g in groups]


def _thread_view(items: list[TaskThread], key: str) -> None:
    for t in items:
        label = md_escape(f"{t.task_id} · {t.name} · {len(t.messages)} message(s) · latest {_fmt(t.latest)}")
        # stable across reruns and unique across cycles: the task and its first chat's id
        with st.expander(label, expanded=False, key=f"{key}_{t.task_id}_{t.chats[0].chat_id}"):
            for c in sorted(t.chats, key=lambda c: c.created):
                st.caption(f"Chat opened {_fmt(c.created)} · members: {', '.join(c.members)}")
                st.text(f"Topic: {c.topic}")  # plan text: plain text only
            for when, body, who in t.messages:  # oldest first, labelled with who wrote it
                st.caption(f"{who or 'SAP Cutover Agent'} · {_fmt(when)}")
                st.text(body)


def _decisions_table(rows: list[ChatPostView]) -> None:
    st.dataframe(pd.DataFrame([{
        "When": _fmt(d.when), "Task ID": d.task_id, "Episode": d.episode, "State": d.state,
        "Members": ", ".join(d.members), "Left out": "; ".join(f"{m}: {r}" for m, r in d.excluded.items()),
        "Reason": d.reason or "",
    } for d in rows]), hide_index=True, width="stretch")


def _chats(cycle_id: int) -> list[ChatView]:
    with Session(get_readonly_engine()) as s:
        return visible_chats(s, principal, tz, cycle_id)


def _decisions(cycle_id: int) -> list[ChatPostView]:
    with Session(get_readonly_engine()) as s:
        return chat_posts(s, principal, tz, cycle_id)


# --- 1. Chat actions and agent decisions (test in progress) ------------------------------------------

QUICK = ["DONE", "BLOCKED", "ON HOLD", "NEED HELP", "(free text only)"]


def _teams_interpretations(cycle_id: int) -> list[Interpretation]:
    with Session(get_readonly_engine()) as s:
        return list(s.scalars(select(Interpretation).where(Interpretation.cycle_id == cycle_id,
                                                           Interpretation.channel == "teams")
                              .order_by(Interpretation.id.desc()).limit(200)))


def _interpretation_table(rows: list[Interpretation]) -> None:
    # a dataframe: every cell is plain text (replies are untrusted)
    st.dataframe(pd.DataFrame([{
        "When (sim)": local(i.sim_utc), "Task": i.task_id or "(no task)", "Sender": i.sender,
        "Intent": i.intent or "not classified",
        "Confidence": f"{i.confidence:.2f}" if i.confidence is not None else "-",
        "Decision": i.decision, "Why": i.decision_reason, "Summary": i.summary, "Evidence": i.evidence_quote,
        "Error": i.error,
    } for i in rows]), hide_index=True, width="stretch")


def _reply_form(chats: list[ChatView]) -> None:
    """Reply in a chat of the test in progress, as one of the people the agent asked into it."""
    latest: dict[str, ChatView] = {}
    for c in sorted(chats, key=lambda c: c.created):  # the newest chat of a task is the thread to answer
        if c.task_id:
            latest[c.task_id] = c
    if not latest:
        st.caption("No chat threads in the test in progress yet: nobody can reply.")
        return
    tasks = sorted(latest)
    r1, r2 = st.columns(2)
    tid = r1.selectbox("Task (has a chat thread)", tasks, key="teams_reply_task",
                       format_func=lambda t: f"{t} — {TASK_NAMES.get(t, '')}")
    thread = latest[tid]
    sender = r2.selectbox("Reply as (asked into this chat)", list(thread.members), key="teams_reply_from")
    kind = st.selectbox("Reply", QUICK, key="teams_reply_kind")
    text = st.text_area("Message", key="teams_reply_text", placeholder="e.g. NEED HELP: transport TR-42 fails")
    if st.button("Send reply", key="teams_reply_send", disabled=not (WRITE and settings.chat_provider == "mock")):
        body = text.strip() if kind == QUICK[-1] else f"{kind}\n\n{text.strip()}".strip()
        try:
            simulate_chat_reply(engine, clock, thread.chat_id, sender, body)
            _flash("success", f"Teams reply stored in the chat about {tid}. The agent reads it on its next tick, "
                              "or press Process replies now.")
        except (ValueError, KeyError) as exc:
            _flash("warning", f"Not stored: {exc}")


def _process_replies_button() -> None:
    if not (WRITE and st.button("Process replies now", key="teams_run_replies")):
        return
    try:
        rr = handlers.run_chat_now(engine, make_chat_provider(settings, engine, clock),
                                   make_mail_provider(settings, engine, clock), make_llm_client(settings), settings,
                                   clock, plan_writer(settings), actor=actor(principal))
    except ValueError as exc:
        _flash("warning", f"Teams replies not processed: {exc}")
    if rr.paused:
        _flash("warning", "Global pause is on: Teams replies were not processed.")
    done = ", ".join(f"{t or '(no task)'} → {a}" for t, a in rr.processed) or "nothing new"
    extra = f"; plan update failed for {', '.join(rr.plan_errors)}" if rr.plan_errors else ""
    _flash("success", f"Teams replies processed: {done} (LLM calls: {rr.llm_calls}){extra}")


def _run_chats_button() -> None:
    if not (WRITE and st.button("Run overdue chats now", key="run_chats")):
        return
    try:
        rep = process_overdue_chats(engine, make_chat_provider(settings, engine, clock), settings, clock)
    except ValueError as exc:
        st.warning(f"Not run: {exc}")
        return
    if rep.paused:
        st.warning("Global pause is on: no chats were opened.")
    else:
        st.success(f"Opened {len(rep.posted)} chat(s)" + (f": {', '.join(rep.posted)}" if rep.posted else "")
                   + (f"; skipped {len(rep.skipped)}" if rep.skipped else "")
                   + ("; hourly cap reached: agent auto-paused" if rep.auto_paused else ""))


with section("Chat actions and agent decisions", "Reply in a chat as an assignee, process Teams replies, open "
             "overdue chats, and see how the agent read and decided (test in progress)", key="sec_teams_actions",
             icon=":material/psychology:"):
    st.markdown("**Reply as this person** · Teams")
    _reply_form(_chats(CURRENT.id))
    _process_replies_button()
    replies = _teams_interpretations(CURRENT.id)
    st.markdown(f"**Interpretation** · how the agent read each Teams reply ({len(replies)})")
    if replies:
        _interpretation_table(replies)
    else:
        st.caption("No Teams replies in the test in progress yet.")
    st.divider()
    _run_chats_button()
    current_decisions = _decisions(CURRENT.id)
    st.markdown(f"**Agent decisions** · who was asked into each chat ({len(current_decisions)})")
    if current_decisions:
        _decisions_table(current_decisions)
    else:
        st.caption("No chat decisions in the test in progress yet.")


# --- 2. In-progress test chats, grouped by task ------------------------------------------------------

current_threads = threads(_chats(CURRENT.id))
with section("In-progress test chats", current_description(CURRENT, sum(len(t.messages) for t in current_threads),
                                                           TZ), key="sec_teams_current", icon=":material/forum:"):
    query = st.text_input("Find a task (ID or name)", key="teams_find", placeholder="e.g. TS-Basis-001 or payroll")
    shown = threads(_chats(CURRENT.id), query) if query else current_threads
    if not current_threads:
        st.caption("No chats in the test in progress yet.")
    elif not shown:
        st.caption("No task matches the search.")
    else:
        st.caption(f"{len(shown)} task(s), newest activity first. Open one to read its thread (oldest first).")
        _thread_view(shown, key="teams_cur")


# --- 3. Old test chats (read-only) --------------------------------------------------------------------


def _old(cycle_id: int) -> list:
    return [*threads(_chats(cycle_id), query), *_decisions(cycle_id), *_teams_interpretations(cycle_id)]


def _old_view(items: list) -> None:
    ths = [x for x in items if isinstance(x, TaskThread)]
    decisions = [x for x in items if isinstance(x, ChatPostView)]
    if ths:
        _thread_view(ths, key="teams_oldthread")
    else:
        st.caption("No chats" + (" match the search." if query else "."))
    if decisions:
        st.caption(f"Agent decisions ({len(decisions)})")
        _decisions_table(decisions)
    interps = [x for x in items if isinstance(x, Interpretation)]
    if interps:
        st.caption(f"Teams replies as the agent read them ({len(interps)})")
        _interpretation_table(interps)


DELETE = DeleteControls(engine, settings, clock, actor=actor(principal), unlocked=WRITE, prefix="teams",
                        label="Delete all old-test chats permanently", flash=_flash)
with section("Old test chats", "Chats and agent decisions of finished test cycles, grouped by task (read-only; "
             "the search above applies here too)", key="sec_teams_old", count=len(OLDS), icon=":material/history:"):
    DELETE.render(OLDS, DELETED)
    old_tests(OLDS, _old, _old_view, TZ, key="teams_old",
              count=lambda items: sum(len(x.messages) for x in items if isinstance(x, TaskThread)))
