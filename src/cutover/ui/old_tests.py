"""Test-cycle helpers for the Simulated Inbox and Simulated Teams pages (Cutover Manager only).

Both pages have three collapsed sections (ui/layout.section):
  1. the actions of the test in progress (Inbox: reply form, Process replies, interpretations;
     Teams: Run overdue chats, agent decisions);
  2. "In-progress test ..." with the current cycle number, start time and count in its header
     line; rows are loaded by the CURRENT cycle_id only, so nothing old can appear there;
  3. "Old test ...": the one delete control at the top, then one collapsed group per finished
     cycle ("started ... – ended ...", count), or ONE combined group above MAX_SEPARATE cycles.
     Read-only: callers render old rows without any write control.
Nested expanders are allowed in sections 2 and 3 of these two pages only (CLAUDE.md); labels
hold only dates, numbers and task IDs from our own code (the page escapes anything else).

The delete control only ENQUEUES the Phase 11 'delete_old_cycles' request for all finished
cycles; the agent re-checks everything (mock mail AND mock chat only, never audit events, never
the test in progress, never records of real sends), deletes in one transaction and records
'test_cycles_deleted'. Shown only to the unlocked Cutover Manager, after a typed DELETE.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

import streamlit as st
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from cutover.clock import Clock
from cutover.config import Settings
from cutover.engine import control_requests as cr
from cutover.engine.test_lab import DELETE_CONFIRM, CycleInfo, delete_refusal, list_cycles
from cutover.ui.common import local

MAX_SEPARATE = 5  # more old cycles than this: one combined group
EMPTY_CURRENT = "Nothing in the test in progress yet."
EMPTY_OLD = "No old tests."


def cycles(engine: Engine) -> tuple[CycleInfo, list[CycleInfo], int]:
    with Session(engine) as s:
        return list_cycles(s)


def current_description(c: CycleInfo, count: int, tz_name: str) -> str:
    """'cycle 3 · started 2026-12-07 10:00 (Asia/Kolkata) · 12' (header line of section 2)."""
    return f"cycle {c.id} · started {local(c.started_utc)} ({tz_name}) · {count}"


def old_label(c: CycleInfo, count: int, tz_name: str) -> str:
    ended = f" – ended {local(c.ended_utc)}" if c.ended_utc else ""
    return f"Old Test · started {local(c.started_utc)}{ended} ({tz_name}) · {count} · cycle {c.id}"


def old_tests(olds: list[CycleInfo], load: Callable[[int], Sequence[Any]], render: Callable[[Sequence[Any]], None],
              tz_name: str, *, key: str, count: Callable[[Sequence[Any]], int] = len) -> None:
    """Finished cycles, newest first, each collapsed and read-only (render gets only that cycle's rows)."""
    if not olds:
        st.caption(EMPTY_OLD)
        return
    loaded = [(c, load(c.id)) for c in olds]
    if len(olds) <= MAX_SEPARATE:
        for c, rows in loaded:
            with st.expander(old_label(c, count(rows), tz_name), expanded=False, key=f"{key}_old_{c.id}"):
                _old_body(rows, render)
        return
    total = sum(count(rows) for _, rows in loaded)
    with st.expander(f"Old Tests · {len(olds)} finished cycles · {total}", expanded=False, key=f"{key}_old_all"):
        for c, rows in loaded:
            st.markdown(f"**{old_label(c, count(rows), tz_name)}**")
            _old_body(rows, render)


def _old_body(rows: Sequence[Any], render: Callable[[Sequence[Any]], None]) -> None:
    if rows:
        render(rows)
    else:
        st.caption("Nothing in this old test.")


class DeleteControls:
    """The one 'Delete all old-test ... permanently' control of a page (all finished cycles)."""

    def __init__(self, engine: Engine, settings: Settings, clock: Clock, *, actor: str, unlocked: bool,
                 prefix: str, label: str, flash: Callable[[str, str], None]) -> None:
        self._engine, self._clock, self._actor, self._prefix, self._flash = engine, clock, actor, prefix, flash
        self.label = label
        self.refusal = delete_refusal(settings)
        self.unlocked = unlocked
        self.enabled = unlocked and self.refusal is None
        self._pending = cr.pending_deletions(engine)
        self._running = cr.agent_running(engine)

    def render(self, olds: list[CycleInfo], deleted: int) -> None:
        if olds and self.refusal and self.unlocked:
            st.caption(f"Old tests cannot be deleted here: {self.refusal}")
        if olds and self.enabled:
            if self._pending:
                st.caption("Deletion of old tests requested: "
                           + ("queued." if self._running else "waiting for the agent."))
            else:
                typed = st.text_input(f"Type {DELETE_CONFIRM} to delete the data of all {len(olds)} finished "
                                      "test cycle(s) permanently (the test in progress and audit events are kept)",
                                      key=f"{self._prefix}_delete_confirm")
                if st.button(self.label, key=f"{self._prefix}_delete_old", disabled=typed != DELETE_CONFIRM):
                    self._submit()
        if deleted:
            st.caption(f"{deleted} old test(s) deleted (their audit events are kept in the Audit log).")

    def _submit(self) -> None:
        rid = cr.enqueue(self._engine, kind=cr.DELETE_OLD_CYCLES, params={"confirm": DELETE_CONFIRM, "cycles": "all"},
                         requested_by=self._actor, clock=self._clock)
        self._flash("success", f"Request #{rid} (delete old tests) queued: "
                    + ("the agent runs it within one poll interval." if self._running
                       else "waiting for the agent, it is not running (docker compose start agent)."))
