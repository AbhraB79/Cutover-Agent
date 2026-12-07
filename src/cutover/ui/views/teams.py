"""Simulated Teams (FR-14, mock ChatProvider): the overdue group chats the agent opened.

Two collapsed sections (leadership requirement 10), each with the test in progress first and
one collapsed "Old Test" group per finished cycle (ui/old_tests.py):
- Interpretation: the agent's decision for each chat (who was asked in, who was left out and
  why). Cutover Manager and Leadership only (engine.queries.chat_posts returns nothing to others).
- Notification: the chats and what was posted. In the test in progress: "Run overdue chats now".
  "Delete old-test messages permanently" (mock mail and mock Teams only).
Old tests are read-only.

What a viewer sees is decided in code (engine.queries.visible_chats): the Cutover Manager and
Leadership see every chat; others see chats about tasks in their scope or chats they are a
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
from cutover.ui.guard import actor, can_write, locked_note
from cutover.ui.layout import section
from cutover.ui.old_tests import DeleteControls, cycles, in_progress, old_tests
from cutover.ui.viewer import viewer_sidebar

settings = get_settings()
engine = get_engine()
clock = SimulatedClock(engine, settings.tz)
tz = settings.tz
TZ = settings.timezone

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


def _fmt(dt) -> str:  # noqa: ANN001
    return dt.astimezone(tz).strftime("%Y-%m-%d %H:%M") if dt else ""


CURRENT, OLDS, DELETED = cycles(engine)
DELETE = DeleteControls(engine, settings, clock, actor=actor(principal), unlocked=WRITE, prefix="teams", flash=_flash)


# --- Interpretation: the agent's decisions ---------------------------------------------------------


def _load_decisions(cycle_id: int) -> list:
    with Session(get_readonly_engine()) as s:
        return chat_posts(s, principal, tz, cycle_id)  # empty for anyone but CM / Leadership (enforced there)


def _decisions(rows: list) -> None:
    st.dataframe(pd.DataFrame([{
        "When": _fmt(d.when), "Task ID": d.task_id, "Episode": d.episode, "State": d.state,
        "Members": ", ".join(d.members), "Left out": "; ".join(f"{m}: {r}" for m, r in d.excluded.items()),
        "Reason": d.reason or "",
    } for d in rows]), hide_index=True, width="stretch")


with section("Interpretation", "The agent's decision for each overdue chat: who was asked in, who was left out "
             "and why", key="sec_teams_interpretation", icon=":material/psychology:"):
    if principal.sees_everything:
        in_progress(CURRENT, _load_decisions(CURRENT.id), TZ, _decisions)
        old_tests(OLDS, _load_decisions, _decisions, TZ, key="teams_interp")
    else:
        st.caption("The agent's chat decisions are shown to the Cutover Manager and Leadership only.")


# --- Notification: the chats ----------------------------------------------------------------------


def _load_chats(cycle_id: int) -> list:
    with Session(get_readonly_engine()) as s:
        return visible_chats(s, principal, tz, cycle_id)


def _chats(chats: list) -> None:
    for c in chats:
        with st.container(border=True):
            st.markdown(f"**{_fmt(c.created)} · {md_escape(c.topic)}**")  # topic = plan text, escaped
            st.text(f"Task: {c.task_id or '-'}\nMembers: {', '.join(c.members)}")
            for when, body in c.messages:
                st.caption(f"SAP Cutover Agent · {_fmt(when)}")
                st.text(body)  # plain text: never rendered as markdown/HTML


def _run_chats_button() -> None:
    if not WRITE:
        locked_note("Run overdue chats now")
        return
    if st.button("Run overdue chats now", key="run_chats"):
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


with section("Notification", "The overdue group chats (FR-14) the agent opened and what it posted",
             key="sec_teams_notification", icon=":material/forum:"):
    in_progress(CURRENT, _load_chats(CURRENT.id), TZ, _chats, before=_run_chats_button)
    old_tests(OLDS, _load_chats, _chats, TZ, key="teams_notif")
    DELETE.render(OLDS, DELETED)
