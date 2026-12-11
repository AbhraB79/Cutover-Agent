"""Client branding on every page for every role (v0.23): logo via st.logo, name as plain sidebar text.

Nothing set = NOTHING drawn, so the screens look exactly as before. The name is shown escaped (never
HTML or markdown); the logo is the re-encoded PNG from engine/branding.py, read through the FileStore
and cached by its content-hash key. Any read problem draws nothing (branding is never worth an error).
"""

from __future__ import annotations

import streamlit as st
from sqlalchemy.orm import Session

from cutover.adapters.file_store import FileStore, make_file_store
from cutover.engine import client_settings as cs
from cutover.ui.common import get_readonly_engine, md_escape, runtime_settings

# v0.26.1: one step above st.logo's largest preset ("large" = 32 px). Pixel heights are capped by
# Streamlit 1.68 at the header height minus padding (52 px); the stored PNG (<= 512 px) stays sharp.
LOGO_HEIGHT_PX = 48


@st.cache_data(max_entries=4, show_spinner=False)
def _logo_bytes(key: str, root: str, _store: FileStore) -> bytes | None:
    """Keys are content hashes, so a cached file never goes stale (root keeps stores apart)."""
    return _store.get(key)


def read_branding() -> tuple[str | None, bytes | None]:
    try:
        settings = runtime_settings()
        with Session(get_readonly_engine()) as s:
            name = cs.get_value(s, settings, cs.BRANDING_NAME)
            key = cs.get_value(s, settings, cs.BRANDING_LOGO)
        return name, (_logo_bytes(key, settings.file_store_dir, make_file_store(settings)) if key else None)
    except Exception:  # noqa: BLE001 - never break a page over branding
        return None, None


def render_branding() -> None:
    name, logo = read_branding()
    if logo:
        st.logo(logo, size=LOGO_HEIGHT_PX)
    if name:
        st.sidebar.markdown(f"**{md_escape(name)}**")
