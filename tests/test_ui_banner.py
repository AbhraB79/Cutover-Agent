"""Phase 3b: red pause / circuit-breaker banner on every page (app router)."""

from datetime import datetime
from pathlib import Path

import pytest
import streamlit as st
from sqlalchemy.orm import Session
from streamlit.testing.v1 import AppTest

from cutover.config import Settings, get_settings
from cutover.db import init_db, make_engine, set_paused
from cutover.engine.outbound_guard import OutboundGuard
from plan_helpers import FixedClock

APP = str(Path(__file__).resolve().parents[1] / "src" / "cutover" / "ui" / "app.py")
SIM = datetime(2026, 12, 5, 4, 30)


@pytest.fixture
def db(tmp_path, monkeypatch, sample_copy):
    url = f"sqlite:///{tmp_path / 'ui.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("PLAN_PATH", str(sample_copy))
    get_settings.cache_clear()
    st.cache_resource.clear()
    engine = make_engine(url)
    init_db(engine)
    yield engine
    engine.dispose()
    get_settings.cache_clear()
    st.cache_resource.clear()


def errors(at) -> list[str]:
    return [e.value for e in at.error]


def test_no_banner_when_running(db):
    at = AppTest.from_file(APP, default_timeout=30).run()
    assert not at.exception and not any("PAUSED" in e or "Circuit breaker" in e for e in errors(at))


def test_manual_pause_banner(db):
    with Session(db) as s, s.begin():
        set_paused(s, True, actor="manager", reason="check", sim_utc=SIM)
    at = AppTest.from_file(APP, default_timeout=30).run()
    assert not at.exception and any("PAUSED" in e for e in errors(at))
    assert not any("Circuit breaker" in e for e in errors(at))


def test_circuit_breaker_banner_until_resumed(db):
    with Session(db) as s, s.begin():
        OutboundGuard(Settings(database_url="sqlite://"), FixedClock(SIM)).trip(
            s, "circuit breaker: MAX_OUTBOUND_PER_HOUR=20 reached", actor="agent", sim_utc=SIM)
    at = AppTest.from_file(APP, default_timeout=30).run()
    assert not at.exception and any("Circuit breaker tripped" in e for e in errors(at))
    with Session(db) as s, s.begin():
        set_paused(s, False, actor="manager", reason="checked the log", sim_utc=SIM)
    at = AppTest.from_file(APP, default_timeout=30).run()
    assert not any("Circuit breaker" in e or "PAUSED" in e for e in errors(at))
