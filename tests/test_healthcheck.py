"""Phase 9 M5: the agent health check follows the heartbeat (real time)."""

from datetime import timedelta

from sqlalchemy.orm import Session

from cutover.config import get_settings
from cutover.db import Heartbeat, init_db, make_engine, utcnow_naive
from cutover.tools import healthcheck


def test_agent_health_follows_heartbeat(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'h.db'}")
    get_settings.cache_clear()
    try:
        engine = make_engine(get_settings().database_url)
        init_db(engine)
        assert healthcheck.check_agent() == (False, "no heartbeat yet")
        with Session(engine) as s, s.begin():
            s.add(Heartbeat(real_utc=utcnow_naive() - timedelta(seconds=10), simulated_utc=utcnow_naive(),
                            host="h", pid=1, loop_count=1))
        assert healthcheck.check_agent()[0]
        with Session(engine) as s, s.begin():
            s.add(Heartbeat(real_utc=utcnow_naive() - timedelta(minutes=10), simulated_utc=utcnow_naive(),
                            host="h", pid=1, loop_count=2))
        ok, msg = healthcheck.check_agent()
        assert not ok and "limit 90s" in msg
        assert healthcheck.main(["x", "agent"]) == 1
        engine.dispose()
    finally:
        get_settings.cache_clear()


def test_ui_health_unreachable_is_unhealthy():
    ok, msg = healthcheck.check_ui("http://127.0.0.1:9/_stcore/health")
    assert not ok and "streamlit health" in msg
