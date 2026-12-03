"""Streamlit UI: `streamlit run src/cutover/ui/app.py`.

Router only: each page lives in ui/views/. (Not "pages/": that folder name makes
Streamlit build its own legacy menu.)
"""

from __future__ import annotations

import streamlit as st

st.set_page_config(page_title="Cutover Agent", layout="wide")

nav = st.navigation([
    st.Page("views/status.py", title="Status", icon=":material/monitor_heart:", default=True),
    st.Page("views/plan.py", title="Plan & Validation", icon=":material/fact_check:"),
    st.Page("views/readiness.py", title="Readiness", icon=":material/play_circle:"),
    st.Page("views/inbox.py", title="Simulated Inbox", icon=":material/mail:"),
])
nav.run()
