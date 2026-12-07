"""Test-cycle groups on the Simulated Inbox and Simulated Teams pages (Phase 11).

Each page shows the test in progress first, then every old test (newest first) with its date.
The Delete buttons only ENQUEUE a 'delete_old_cycles' request; the agent re-checks everything
(mock providers only, never audit events, never the test in progress, never records of real
sends) and deletes in one transaction. They are shown only with mock mail AND mock chat, to the
Cutover Manager who unlocked write actions (admin password), after a typed DELETE.
"""

from __future__ import annotations

from collections.abc import Callable

import streamlit as st
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from cutover.clock import Clock
from cutover.config import Settings
from cutover.engine import control_requests as cr
from cutover.engine.test_lab import DELETE_CONFIRM, CycleInfo, delete_refusal, list_cycles
from cutover.ui.common import local


def cycles(engine: Engine) -> tuple[CycleInfo, list[CycleInfo], int]:
    with Session(engine) as s:
        return list_cycles(s)


def current_header(c: CycleInfo, tz_name: str) -> None:
    st.markdown(f"**In-progress test** · cycle {c.id}, started {local(c.started_utc)} ({tz_name})")


def old_header(c: CycleInfo, tz_name: str) -> None:
    ended = f", ended {local(c.ended_utc)}" if c.ended_utc else ""
    st.markdown(f"**Old test** · started {local(c.started_utc)}{ended} ({tz_name}) · cycle {c.id}")


class DeleteControls:
    """The per-cycle Delete buttons and 'Delete all old tests' of one page."""

    def __init__(self, engine: Engine, settings: Settings, clock: Clock, *, actor: str, unlocked: bool,
                 prefix: str, flash: Callable[[str, str], None]) -> None:
        self._engine, self._clock, self._actor, self._prefix, self._flash = engine, clock, actor, prefix, flash
        self.refusal = delete_refusal(settings)
        self.enabled = unlocked and self.refusal is None
        self._pending = cr.pending_deletions(engine)
        self._running = cr.agent_running(engine)
        self._confirmed = False

    def confirm_box(self) -> None:
        if self.enabled:
            typed = st.text_input(f"Type {DELETE_CONFIRM} to permanently delete old test data "
                                  "(messages, notifications, interpretations, chats; audit events are kept)",
                                  key=f"{self._prefix}_delete_confirm")
            self._confirmed = typed == DELETE_CONFIRM

    def _waiting(self) -> str:
        return "queued" if self._running else "waiting for the agent"

    def button(self, c: CycleInfo) -> None:
        if not self.enabled:
            return
        if self._pending == "all" or (isinstance(self._pending, set) and c.id in self._pending):
            st.caption(f"Deletion requested: {self._waiting()}.")
        elif st.button(f"Delete this old test (cycle {c.id})", key=f"{self._prefix}_delete_{c.id}",
                       disabled=not self._confirmed):
            self._submit([c.id])

    def all_button(self, olds: list[CycleInfo]) -> None:
        if not self.enabled or not olds:
            return
        if self._pending == "all":
            st.caption(f"Deletion of all old tests requested: {self._waiting()}.")
        elif st.button("Delete all old tests", key=f"{self._prefix}_delete_all", disabled=not self._confirmed):
            self._submit("all")

    def _submit(self, target: list[int] | str) -> None:
        rid = cr.enqueue(self._engine, kind=cr.DELETE_OLD_CYCLES, params={"confirm": DELETE_CONFIRM, "cycles": target},
                         requested_by=self._actor, clock=self._clock)
        self._flash("success", f"Request #{rid} (delete old tests) queued: "
                    + ("the agent runs it within one poll interval." if self._running
                       else "waiting for the agent, it is not running (docker compose start agent)."))
