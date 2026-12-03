"""Shared helpers for UI pages."""

from __future__ import annotations

from datetime import UTC, datetime

import streamlit as st
from sqlalchemy import Engine

from cutover.config import get_settings
from cutover.db import init_db, make_engine


@st.cache_resource
def get_engine() -> Engine:
    """One engine per UI process (Streamlit reruns the script on every interaction)."""
    engine = make_engine(get_settings().database_url)
    init_db(engine)  # so pages work even if the UI starts before the agent
    return engine


def local(dt: datetime | None, fmt: str = "%Y-%m-%d %H:%M") -> str:
    """Stored naive-UTC datetime -> display string in TIMEZONE."""
    if dt is None:
        return ""
    return dt.replace(tzinfo=UTC).astimezone(get_settings().tz).strftime(fmt)
