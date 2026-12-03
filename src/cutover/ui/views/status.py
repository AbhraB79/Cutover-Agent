"""Status page: is the agent alive (latest heartbeat), the FR-13 dashboard email
schedule (last / next, and 'send now' for the Cutover Manager) and the effective
configuration with secrets masked."""

from __future__ import annotations

from datetime import UTC

import pandas as pd
import streamlit as st
from sqlalchemy.orm import Session

from cutover.adapters.mail_factory import make_mail_provider
from cutover.clock import SimulatedClock
from cutover.config import get_settings
from cutover.db import latest_heartbeat, utcnow_naive
from cutover.engine.dashboard_email import last_and_next, send_digest
from cutover.agent.lease import current_holder
from cutover.ui.common import get_engine
from cutover.ui.guard import actor, can_write, locked_note
from cutover.ui.viewer import viewer_sidebar

settings = get_settings()
engine = get_engine()
tz = settings.tz

st.title("SAP Cutover Agent — status")
principal = viewer_sidebar()
WRITE = can_write(principal)
if st.button("Refresh"):
    st.rerun()

st.subheader("Agent heartbeat")
with Session(engine) as s:
    hb = latest_heartbeat(s)

if hb is None:
    st.warning("No heartbeat yet. Is the agent container running?")
else:
    age_s = (utcnow_naive() - hb.real_utc).total_seconds()
    stale_after = 3 * settings.poll_interval_seconds
    if age_s <= stale_after:
        st.success(f"Agent alive — last heartbeat {age_s:.0f}s ago")
    else:
        st.error(f"Agent stale — last heartbeat {age_s:.0f}s ago (threshold {stale_after}s)")
    c1, c2, c3 = st.columns(3)
    c1.metric("Last heartbeat (real)", hb.real_utc.replace(tzinfo=UTC).astimezone(tz).strftime("%Y-%m-%d %H:%M:%S %Z"))
    c2.metric("Simulated time at heartbeat", hb.simulated_utc.replace(tzinfo=UTC).astimezone(tz).strftime("%Y-%m-%d %H:%M:%S %Z"))
    c3.metric("Loop #", hb.loop_count)
    st.caption(f"host={hb.host} pid={hb.pid}")

holder, expires, alive = current_holder(engine)
if alive:
    st.caption(f"Active agent instance (lease): {holder}")
else:
    st.warning("No agent holds the lease: no agent instance is active.")

offset = SimulatedClock(engine, tz).offset()
if offset.total_seconds():
    st.info(f"Simulated clock offset: +{offset}  (real email sending is blocked while this is non-zero)")
else:
    st.caption("Simulated clock offset: 0 (real time)")

st.subheader("Dashboard email (FR-13)")
clock = SimulatedClock(engine, tz)
now = clock.now()
last, nxt = last_and_next(engine, settings, now)
d1, d2 = st.columns(2)
d1.metric("Last digest (simulated)", last.sim_utc.replace(tzinfo=UTC).astimezone(tz).strftime("%Y-%m-%d %H:%M")
          if last else "none yet")
d2.metric("Next scheduled (simulated)", nxt.strftime("%Y-%m-%d %H:%M"))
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

if principal is None or not principal.sees_everything:
    st.stop()  # configuration is for the Cutover Manager and Leadership
st.subheader("Configuration (secrets masked)")
cfg = settings.masked_dict()
st.dataframe(
    pd.DataFrame({"Setting": list(cfg.keys()), "Value": list(cfg.values())}),
    hide_index=True,
    width="stretch",
)
