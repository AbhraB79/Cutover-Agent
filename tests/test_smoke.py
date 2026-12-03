"""Smoke test: config + DB + clock + one agent tick work together."""

from datetime import timedelta

from sqlalchemy import text
from sqlalchemy.orm import Session

from cutover.agent.main import tick
from cutover.clock import SimulatedClock
from cutover.config import Settings
from cutover.db import init_db, latest_heartbeat, make_engine


def test_foundation_smoke(tmp_path, monkeypatch):
    db_file = tmp_path / "sub" / "cutover.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_file}")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-secret-value")
    monkeypatch.setenv("ALLOWLIST_EMAILS", " Tester1@Example.com, tester2@example.com ,")
    settings = Settings()

    # config: safe defaults, list parsing, secret masking
    assert settings.dry_run is True and settings.mail_provider == "mock"
    assert settings.allowlist_emails == ["tester1@example.com", "tester2@example.com"]
    assert "sk-test-secret-value" not in str(settings.masked_dict())

    # db: WAL mode on, tables created
    engine = make_engine(settings.database_url)
    init_db(engine)
    with engine.connect() as conn:
        assert conn.execute(text("PRAGMA journal_mode")).scalar() == "wal"

    # clock: offset stored in DB shifts now()
    clock = SimulatedClock(engine, settings.tz)
    before = clock.now()
    clock.advance(timedelta(hours=1))
    assert clock.now() - before >= timedelta(hours=1)
    assert clock.is_simulated()

    # agent: one tick writes a heartbeat
    tick(engine, clock, settings, loop_count=1)
    with Session(engine) as s:
        hb = latest_heartbeat(s)
    assert hb is not None and hb.loop_count == 1
    assert hb.simulated_utc - hb.real_utc >= timedelta(minutes=59)
