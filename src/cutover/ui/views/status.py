"""Status page (Cutover Manager only): is the agent alive (latest heartbeat), the FR-13
dashboard email schedule (last / next, and 'send now') and the effective configuration
with secrets masked.

Access (Phase 10): require_role() stops every other role before anything is read. The
menu also hides the page for them (ui/nav.py), but that is cosmetic only.
"""

from __future__ import annotations

from datetime import UTC

import pandas as pd
import streamlit as st
from sqlalchemy.orm import Session

from cutover.adapters.mail_factory import make_mail_provider
from cutover.agent.lease import current_holder
from cutover.clock import SimulatedClock
from cutover.db import latest_heartbeat, utcnow_naive
from cutover.engine.access import Role
from cutover.engine.allowlist import SOURCE_ADMIN, effective_allowlist
from cutover.engine.dashboard_email import last_and_next, send_digest
from cutover.engine.ms_connection import ms_status
from cutover.engine.plan_location import source_status, status_line
from cutover.engine.plan_writeback import acknowledge_external_change, external_change, writeback_status
from cutover.ui.common import get_engine, local, md_escape, runtime_settings
from cutover.ui.guard import actor, can_write, cutover_manager_actor, locked_note
from cutover.ui.layout import section, tile_row
from cutover.ui.viewer import require_role, viewer_sidebar

settings = runtime_settings()
tz = settings.tz

st.title("SAP Cutover Agent — status")
principal = require_role(viewer_sidebar(), Role.CUTOVER_MANAGER, page="Status")  # before ANY data is read
engine = get_engine()
WRITE = can_write(principal)
if st.button("Refresh"):
    st.rerun()


def _t(dt, fmt: str = "%Y-%m-%d %H:%M:%S %Z") -> str:  # noqa: ANN001
    return dt.replace(tzinfo=UTC).astimezone(tz).strftime(fmt)


with Session(engine) as s:
    hb = latest_heartbeat(s)
holder, expires, alive = current_holder(engine)
clock = SimulatedClock(engine, tz)
offset = clock.offset()

# --- headline (always visible) ------------------------------------------------------------
st.subheader("Agent heartbeat")
if hb is None:
    st.warning("No heartbeat yet. Is the agent container running?")
else:
    age_s = (utcnow_naive() - hb.real_utc).total_seconds()
    stale_after = 3 * settings.poll_interval_seconds
    if age_s <= stale_after:
        st.success(f"Agent alive — last heartbeat {age_s:.0f}s ago")
    else:
        st.error(f"Agent stale — last heartbeat {age_s:.0f}s ago (threshold {stale_after}s)")
if not alive:
    st.warning("No agent holds the lease: no agent instance is active.")
if offset.total_seconds():
    st.info(f"Simulated clock offset: +{offset}  (real email sending is blocked while this is non-zero)")
# v0.24: the plan source and its last read, in one line (detail: the Admin tab)
with Session(engine) as s:
    plan_src = source_status(s, settings)
(st.caption if plan_src.ok is not False else st.warning)(md_escape(status_line(plan_src, local)))
# v0.26: external change of the SharePoint plan (kept until acknowledged), write-back, Microsoft secret expiry
with Session(engine) as s:
    ext = external_change(s)
    wb_state = writeback_status(s, settings) if plan_src.source_type == "sharepoint" else None
if ext is not None and not ext.acknowledged:
    (st.error if ext.in_progress else st.warning)(
        f"The SharePoint plan was changed OUTSIDE the agent ({local(ext.at)}; last modified by "
        f"{md_escape(ext.modified_by or 'unknown')}; eTag {md_escape(ext.old_etag or '-')} → "
        f"{md_escape(ext.new_etag or '-')})" + (" DURING the cutover" if ext.in_progress else "")
        + ". It was imported with the normal rules; check the Audit log (plan_changed_externally).")
    if WRITE:
        if st.button("Acknowledge", key="status_ack_external", help="Recorded in the audit log."):
            acknowledge_external_change(engine, cutover_manager_actor(), settings, clock=clock)
            st.rerun()
    else:
        locked_note("Acknowledge")
if wb_state is not None:
    st.caption(md_escape(f"SharePoint write-back: {'on' if wb_state['enabled'] else 'off'} ({wb_state['mode']})"
                         + (f" · last problem: {wb_state['error']}" if wb_state["error"] else "")))
ms_warn = ms_status(engine, settings, utcnow_naive().date()).expiry_warning
if ms_warn:
    st.warning(f"Microsoft connection: {ms_warn}.")

# --- details --------------------------------------------------------------------------------
with section("Heartbeat details", "Last agent loop: real and simulated time, loop number, host",
             key="sec_status_hb", icon=":material/monitor_heart:"):
    if hb is None:
        st.caption("No heartbeat yet.")
    else:
        with tile_row("status_hb", long_values=True):
            st.metric("Last heartbeat (real)", _t(hb.real_utc))
            st.metric("Simulated time at heartbeat", _t(hb.simulated_utc))
            st.metric("Loop #", hb.loop_count)
        st.caption(f"host={hb.host} pid={hb.pid}")

with section("Agent instance and clock", "Which agent holds the single-instance lease; simulated clock offset",
             key="sec_status_lease", icon=":material/schedule:"):
    st.caption(f"Active agent instance (lease): {holder}" if alive else "No agent holds the lease.")
    st.caption(f"Simulated clock offset: +{offset}" if offset.total_seconds()
               else "Simulated clock offset: 0 (real time)")

now = clock.now()
last, nxt = last_and_next(engine, settings, now)
with section("Dashboard email (FR-13)", "Last and next digest to the Cutover Manager and Leadership; send now",
             key="sec_status_digest", icon=":material/mail:"):
    with tile_row("status_digest", long_values=True):
        st.metric("Last digest (simulated)", _t(last.sim_utc, "%Y-%m-%d %H:%M") if last else "none yet")
        st.metric("Next scheduled (simulated)", nxt.strftime("%Y-%m-%d %H:%M"))
    st.caption(f"Every {settings.dashboard_email_interval_min} min (DASHBOARD_EMAIL_INTERVAL_MIN) to the Cutover "
               "Manager(s) and Leadership. Same rules as all email: pause, allow-list, DRY_RUN, hourly cap.")
    if WRITE:
        if st.button("Send dashboard email now", key="send_digest"):
            try:
                rep = send_digest(engine, make_mail_provider(settings, engine, clock), settings, clock, manual=True,
                                  actor=actor(principal))
            except ValueError as exc:
                st.warning(f"Not sent: {exc}")
            else:
                if rep.paused:
                    st.warning("Global pause is on: nothing was sent.")
                else:
                    st.success(f"Dashboard email: sent {len(rep.notify.sent)}, skipped {len(rep.notify.skipped)}, "
                               f"dry run {len(rep.notify.dry_run)}, failed {len(rep.notify.failed)}"
                               + ("; hourly cap reached: agent auto-paused" if rep.notify.auto_paused else ""))
    else:
        locked_note("Send dashboard email now")

st.subheader("Configuration (secrets masked)")
with Session(get_engine()) as _s:
    _allow = effective_allowlist(_s, settings)
if _allow.source == SOURCE_ADMIN:
    st.caption(f"Effective allow-list: {len(_allow.emails)} address(es) from the Admin upload of "
               f"{local(_allow.uploaded_utc)} (ALLOWLIST_EMAILS below shows this effective list).")
else:
    st.caption(f"Effective allow-list: {len(_allow.emails)} address(es) from ALLOWLIST_EMAILS (.env).")
cfg = settings.masked_dict()
with section("Effective configuration", "Every setting the agent runs with; passwords and keys masked",
             key="sec_status_cfg", count=len(cfg), icon=":material/settings:"):
    st.dataframe(pd.DataFrame({"Setting": list(cfg.keys()), "Value": list(cfg.values())}),
                 hide_index=True, width="stretch")
