"""Streamlit UI: `streamlit run src/cutover/ui/app.py`.

Router only: each page lives in ui/views/. (Not "pages/": that folder name makes
Streamlit build its own legacy menu.) The menu lists only the pages the stored viewer
role may open (ui/nav.py); each restricted page checks the role again in its own code.
Theme: .streamlit/config.toml (palette in ui/theme.py); page CSS (theme.PAGE_CSS: tile rows +
Dashboard header) injected once here. v0.23: client branding (ui/branding.py) on every page.
"""

from __future__ import annotations

import streamlit as st

st.set_page_config(page_title="Cutover Agent", layout="wide")

from cutover.ui.branding import render_branding  # noqa: E402 - after set_page_config
from cutover.ui.common import pause_banner  # noqa: E402
from cutover.ui.nav import pages_for  # noqa: E402
from cutover.ui.theme import PAGE_CSS  # noqa: E402
from cutover.ui.viewer import stored_role  # noqa: E402

nav = st.navigation([st.Page(p.path, title=p.title, icon=p.icon, default=p.default)
                     for p in pages_for(stored_role())])
st.html(PAGE_CSS)  # every page: tile rows (ui/layout.tile_row) + Dashboard header (ui/dashboard_header.py)
render_branding()  # v0.23: client logo + name on every page; nothing set = nothing drawn
pause_banner()
nav.run()
