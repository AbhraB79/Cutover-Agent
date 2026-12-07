"""Streamlit UI: `streamlit run src/cutover/ui/app.py`.

Router only: each page lives in ui/views/. (Not "pages/": that folder name makes
Streamlit build its own legacy menu.)
"""

from __future__ import annotations

import streamlit as st

st.set_page_config(page_title="Cutover Agent", layout="wide")

from cutover.ui.common import pause_banner  # noqa: E402 - after set_page_config

nav = st.navigation([
    st.Page("views/dashboard.py", title="Dashboard", icon=":material/dashboard:", default=True),
    st.Page("views/chat.py", title="Chat", icon=":material/chat:"),
    st.Page("views/status.py", title="Status", icon=":material/monitor_heart:"),
    st.Page("views/plan.py", title="Plan & Validation", icon=":material/fact_check:"),
    st.Page("views/readiness.py", title="Readiness", icon=":material/play_circle:"),
    st.Page("views/inbox.py", title="Simulated Inbox", icon=":material/mail:"),
    st.Page("views/teams.py", title="Simulated Teams", icon=":material/forum:"),
    st.Page("views/audit.py", title="Audit log", icon=":material/history:"),
    st.Page("views/test_lab.py", title="Test lab", icon=":material/science:"),
])
pause_banner()
nav.run()
