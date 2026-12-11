"""Shared helpers for UI pages."""

from __future__ import annotations

import re
from datetime import UTC, datetime

import streamlit as st
from sqlalchemy import Engine

from sqlalchemy import select
from sqlalchemy.orm import Session

from cutover.config import Settings, get_settings
from cutover.db import (
    PAUSE_CAUSE_CIRCUIT_BREAKER,
    Event,
    init_db,
    is_paused,
    make_engine,
    make_readonly_engine,
    pause_cause,
)
from cutover.engine.allowlist import resolve_settings
from cutover.engine.runtime_config import fail_closed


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


def runtime_settings() -> Settings:
    """Settings for this page run: allowlist_emails is the EFFECTIVE allow-list (v0.23) and plan_path the plan
    file in force (v0.24) (engine/runtime_config.resolve_settings: the SAME object as get_settings() while
    nothing is configured in the Admin tab). Every UI page takes its Settings from here;
    tests/test_allowlist_effective.py checks it statically. Unreadable -> fail closed (empty allow-list,
    unresolvable plan path), never the possibly wider .env list or a possibly different .env plan file."""
    base = get_settings()
    try:
        with Session(get_engine()) as s:
            return resolve_settings(s, base)
    except Exception:  # noqa: BLE001 - DB busy: nothing may be mailed (or read from / written to the plan)
        return fail_closed(base)


_MD_SPECIAL = re.compile(r"([\\`*_{}\[\]()#+\-.!|<>~$:])")


def md_escape(text: str) -> str:
    """Show untrusted text through st.markdown without it becoming links, images or HTML."""
    return _MD_SPECIAL.sub(r"\\\1", text)


def pause_banner() -> None:
    """Red banner on EVERY page while the agent is paused (golden rule 4). A circuit-breaker
    pause (MAX_OUTBOUND_PER_HOUR reached) says so and stays until the Cutover Manager resumes."""
    with Session(get_readonly_engine()) as s:
        if not is_paused(s):
            return
        cause = pause_cause(s)
        trip = s.scalars(select(Event).where(Event.event_type == "circuit_breaker_tripped")
                         .order_by(Event.id.desc()).limit(1)).first() if cause else None
    if cause == PAUSE_CAUSE_CIRCUIT_BREAKER:
        when = f" at {local(trip.real_utc)}" if trip is not None else ""
        st.error(f"🔴 **Circuit breaker tripped{when}**: MAX_OUTBOUND_PER_HOUR was reached, so the agent paused "
                 "itself. Nothing is sent, read or escalated until the Cutover Manager checks the outbound log "
                 "and resumes the agent on the Readiness page.")
    else:
        st.error("⏸ The agent is PAUSED: no emails, reply processing or follow-ups until the Cutover Manager "
                 "resumes it.")
