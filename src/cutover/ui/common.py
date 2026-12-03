"""Shared helpers for UI pages."""

from __future__ import annotations

import re
from datetime import UTC, datetime

import streamlit as st
from sqlalchemy import Engine

from cutover.config import get_settings
from cutover.db import init_db, make_engine, make_readonly_engine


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


@st.cache_resource
def get_readonly_engine() -> Engine:
    """Read-only connection for the dashboard and the chatbot (writes fail in SQLite itself)."""
    get_engine()  # make sure the schema exists before opening read-only
    return make_readonly_engine(get_settings().database_url)


_MD_SPECIAL = re.compile(r"([\\`*_{}\[\]()#+\-.!|<>~$:])")


def md_escape(text: str) -> str:
    """Show untrusted text through st.markdown without it becoming links, images or HTML."""
    return _MD_SPECIAL.sub(r"\\\1", text)
