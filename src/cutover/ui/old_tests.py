"""Test-cycle groups on the Simulated Inbox and Simulated Teams pages (Phase 11; restyled per
leadership requirements 9 and 10).

Inside each of the page's two sections ("Interpretation", "Notification"):
  1. "In-Progress test" first: the current cycle's start time and item count, then its content;
  2. one collapsed "Old Test" expander per finished cycle (start, end, count), or ONE combined
     expander when there are more than MAX_SEPARATE old cycles. An old cycle's rows are loaded
     by its own cycle_id, so nothing old is ever mixed into the In-Progress list, and old
     groups are read-only (callers render them without any write control).
Nested expanders are allowed on these two pages only (CLAUDE.md); labels hold only dates and
numbers from our own code, never plan or email text.

"Delete old-test messages permanently" only ENQUEUES the Phase 11 'delete_old_cycles' request for
all finished cycles; the agent re-checks everything (mock providers only, never audit events,
never the test in progress, never records of real sends) and deletes in one transaction. It is
shown only with mock mail AND mock chat, to the Cutover Manager who unlocked write actions
(admin password), after a typed DELETE.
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

MAX_SEPARATE = 5  # more old cycles than this: one combined "Old tests" expander
EMPTY = "No messages in the test in progress yet."
DELETE_LABEL = "Delete old-test messages permanently"


def cycles(engine: Engine) -> tuple[CycleInfo, list[CycleInfo], int]:
    with Session(engine) as s:
        return list_cycles(s)


def current_label(c: CycleInfo, count: int, tz_name: str) -> str:
    return f"**In-Progress test** · started {local(c.started_utc)} ({tz_name}) · {count} · cycle {c.id}"


def old_label(c: CycleInfo, count: int, tz_name: str) -> str:
    ended = f" – ended {local(c.ended_utc)}" if c.ended_utc else ""
    return f"Old Test · started {local(c.started_utc)}{ended} ({tz_name}) · {count} · cycle {c.id}"


def in_progress(c: CycleInfo, rows: Sequence[Any], tz_name: str, render: Callable[[Sequence[Any]], None],
                before: Callable[[], None] | None = None) -> None:
    """The current cycle: header with its count, optional write controls (before), then its rows."""
    st.markdown(current_label(c, len(rows), tz_name))
    if before is not None:
        before()
    if rows:
        render(rows)
    else:
        st.caption(EMPTY)


def old_tests(olds: list[CycleInfo], load: Callable[[int], Sequence[Any]], render: Callable[[Sequence[Any]], None],
              tz_name: str, *, key: str) -> None:
    """Finished cycles, newest first, each collapsed and read-only (render gets only that cycle's rows)."""
    if not olds:
        return
    loaded = [(c, load(c.id)) for c in olds]
    if len(olds) <= MAX_SEPARATE:
        for c, rows in loaded:
            with st.expander(old_label(c, len(rows), tz_name), expanded=False, key=f"{key}_old_{c.id}"):
                _old_body(rows, render)
        return
    total = sum(len(rows) for _, rows in loaded)
    with st.expander(f"Old Tests · {len(olds)} finished cycles · {total}", expanded=False, key=f"{key}_old_all"):
        for c, rows in loaded:
            st.markdown(f"**{old_label(c, len(rows), tz_name)}**")
            _old_body(rows, render)


def _old_body(rows: Sequence[Any], render: Callable[[Sequence[Any]], None]) -> None:
    if rows:
        render(rows)
    else:
        st.caption("Nothing in this old test.")


class DeleteControls:
    """The one 'Delete old-test messages permanently' control of a page (all finished cycles)."""

    def __init__(self, engine: Engine, settings: Settings, clock: Clock, *, actor: str, unlocked: bool,
                 prefix: str, flash: Callable[[str, str], None]) -> None:
        self._engine, self._clock, self._actor, self._prefix, self._flash = engine, clock, actor, prefix, flash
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
                typed = st.text_input(f"Type {DELETE_CONFIRM} to delete the messages of all {len(olds)} finished "
                                      "test cycle(s) permanently (the test in progress and audit events are kept)",
                                      key=f"{self._prefix}_delete_confirm")
                if st.button(DELETE_LABEL, key=f"{self._prefix}_delete_old", disabled=typed != DELETE_CONFIRM):
                    self._submit()
        if deleted:
            st.caption(f"{deleted} old test(s) deleted (their audit events are kept in the Audit log).")

    def _submit(self) -> None:
        rid = cr.enqueue(self._engine, kind=cr.DELETE_OLD_CYCLES, params={"confirm": DELETE_CONFIRM, "cycles": "all"},
                         requested_by=self._actor, clock=self._clock)
        self._flash("success", f"Request #{rid} (delete old-test messages) queued: "
                    + ("the agent runs it within one poll interval." if self._running
                       else "waiting for the agent, it is not running (docker compose start agent)."))
