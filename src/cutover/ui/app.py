"""Streamlit UI: `streamlit run src/cutover/ui/app.py`.

Phase 0: show whether the agent is alive (latest heartbeat) and the effective
configuration with secrets masked. Read-only: nothing here changes agent state yet.
"""

from __future__ import annotations

from datetime import UTC

import pandas as pd
import streamlit as st
from sqlalchemy.orm import Session

from cutover.clock import SimulatedClock
from cutover.config import get_settings
from cutover.db import init_db, latest_heartbeat, make_engine, utcnow_naive

st.set_page_config(page_title="Cutover Agent", layout="wide")


@st.cache_resource
def _engine():
    """One engine per UI process (Streamlit reruns the script on every interaction)."""
    engine = make_engine(get_settings().database_url)
    init_db(engine)  # so the page works even if the UI starts before the agent
    return engine


settings = get_settings()
engine = _engine()
tz = settings.tz

st.title("SAP Cutover Agent — status")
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

offset = SimulatedClock(engine, tz).offset()
if offset.total_seconds():
    st.info(f"Simulated clock offset: +{offset}  (real email sending is blocked while this is non-zero)")
else:
    st.caption("Simulated clock offset: 0 (real time)")

st.subheader("Configuration (secrets masked)")
cfg = settings.masked_dict()
st.dataframe(
    pd.DataFrame({"Setting": list(cfg.keys()), "Value": list(cfg.values())}),
    hide_index=True,
    width="stretch",
)
