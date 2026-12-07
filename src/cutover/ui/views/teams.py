"""Simulated Teams (FR-14, mock ChatProvider), Cutover Manager only.

Simulation testing is done by the cutover management team only: the navigation lists this page
for the Cutover Manager alone (ui/nav.py), and the page calls viewer.require_role before reading
anything, so a typed URL shows "Access denied" and nothing else.

Three collapsed sections, top to bottom:
  1. Chat actions and agent decisions: "Run overdue chats now" and, for the test in progress,
     the agent's decision per chat (who was asked in, who was left out and why).
  2. In-progress test chats (cycle, start, count in the header): the current cycle's chats GROUPED
     BY TASK ID, one collapsed expander per task (task ID, name, message count, latest message;
     newest activity first), the thread oldest first when opened. A search box filters by task ID
     or name.
  3. Old test chats: "Delete all old-test chats permanently" at the top, then per finished cycle
     the same per-task grouping and that cycle's agent decisions. Read-only.
Message text is untrusted plan data: plain text only (st.text, escaped labels).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

import pandas as pd
import streamlit as st
from sqlalchemy import select
from sqlalchemy.orm import Session

from cutover.adapters.chat_factory import make_chat_provider
from cutover.clock import SimulatedClock
from cutover.config import get_settings
from cutover.db import Task
from cutover.engine.access import Role
from cutover.engine.overdue_chat import process_overdue_chats
from cutover.engine.queries import ChatPostView, ChatView, chat_posts, visible_chats
from cutover.ui.common import get_engine, get_readonly_engine, md_escape
from cutover.ui.guard import actor, can_write
from cutover.ui.layout import section
from cutover.ui.old_tests import DeleteControls, current_description, cycles, old_tests
from cutover.ui.viewer import require_role, viewer_sidebar

settings = get_settings()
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
    def messages(self) -> list[tuple[datetime, str, ChatView]]:
        """Every post of every chat about the task, oldest first."""
        return sorted(((when, body, c) for c in self.chats for when, body in c.messages), key=lambda x: x[0])

    @property
    def latest(self) -> datetime | None:
        times = [when for when, _, _ in self.messages] or [c.created for c in self.chats]
        return max(times) if times else None


def threads(chats: list[ChatView], query: str = "") -> list[TaskThread]:
    """Chats grouped by task ID, newest activity first; query filters by task ID or name (case-insensitive)."""
    by: dict[str, TaskThread] = {}
    for c in chats:
        tid = c.task_id or "(no task)"
        by.setdefault(tid, TaskThread(tid, TASK_NAMES.get(c.task_id or "", "") or "")).chats.append(c)
    q = query.strip().casefold()
    out = [t for t in by.values() if not q or q in t.task_id.casefold() or q in t.name.casefold()]
    return sorted(out, key=lambda t: (t.latest is not None, t.latest), reverse=True)


def _thread_view(items: list[TaskThread], key: str) -> None:
    for t in items:
        label = md_escape(f"{t.task_id} · {t.name} · {len(t.messages)} message(s) · latest {_fmt(t.latest)}")
        # stable across reruns and unique across cycles: the task and its first chat's id
        with st.expander(label, expanded=False, key=f"{key}_{t.task_id}_{t.chats[0].chat_id}"):
            for c in sorted(t.chats, key=lambda c: c.created):
                st.caption(f"Chat opened {_fmt(c.created)} · members: {', '.join(c.members)}")
                st.text(f"Topic: {c.topic}")  # plan text: plain text only
            for when, body, _ in t.messages:  # oldest first
                st.caption(f"SAP Cutover Agent · {_fmt(when)}")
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


with section("Chat actions and agent decisions", "Open overdue chats now, and see who the agent asked in or "
             "left out and why (test in progress)", key="sec_teams_actions", icon=":material/psychology:"):
    _run_chats_button()
    current_decisions = _decisions(CURRENT.id)
    st.markdown(f"**Agent decisions** ({len(current_decisions)})")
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
    return [*threads(_chats(cycle_id), query), *_decisions(cycle_id)]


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


DELETE = DeleteControls(engine, settings, clock, actor=actor(principal), unlocked=WRITE, prefix="teams",
                        label="Delete all old-test chats permanently", flash=_flash)
with section("Old test chats", "Chats and agent decisions of finished test cycles, grouped by task (read-only; "
             "the search above applies here too)", key="sec_teams_old", count=len(OLDS), icon=":material/history:"):
    DELETE.render(OLDS, DELETED)
    old_tests(OLDS, _old, _old_view, TZ, key="teams_old",
              count=lambda items: sum(len(x.messages) for x in items if isinstance(x, TaskThread)))
