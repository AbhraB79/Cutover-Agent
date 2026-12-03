"""Phase 9: the agent loop survives failing steps (H2) and only one agent runs (H3)."""

from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from cutover.adapters.mail_mock import MockMailProvider
from cutover.agent import main
from cutover.agent.lease import acquire, current_holder, release
from cutover.config import Settings
from cutover.db import Event, Message, init_db, make_engine, utcnow_naive
from cutover.engine.plan_store import run_import
from cutover.adapters.plan_excel import ExcelPlanSource
from plan_helpers import FixedClock, write_plan
from test_followup_runner import at

T1 = "tester1@example.com"


def settings(**kw):
    kw.setdefault("cutover_manager_email", T1)
    return Settings(database_url="sqlite://", allowlist_emails=T1, **kw)


@pytest.fixture
def env(tmp_path):
    path = write_plan(tmp_path / "plan.xlsx", [
        {"Task ID": "A", "Task Name": "Open client", "Stream": "Basis", "Primary Email": T1, "Assigned To": "x",
         "Start Date": None, "Duration": "1h", "Status": "Not Started"}])
    engine = make_engine(f"sqlite:///{tmp_path / 'db.sqlite'}")
    init_db(engine)
    clock = FixedClock(at(8))
    run_import(engine, ExcelPlanSource(path), settings(), clock, actor="test")
    yield engine, clock, tmp_path
    engine.dispose()


def events(engine, etype):
    with Session(engine) as s:
        return list(s.scalars(select(Event).where(Event.event_type == etype).order_by(Event.id)))


@pytest.mark.parametrize("broken", ["process_followups", "check_forecast", "send_digest"])
def test_a_failing_step_does_not_stop_the_others(env, monkeypatch, broken):
    engine, clock, _ = env

    def boom(*a, **k):
        raise RuntimeError("secret body text that must not reach the audit trail")

    monkeypatch.setattr(main, broken, boom)
    for loop in (1, 2, 3):
        main.tick(engine, clock, settings(), loop, mailer=MockMailProvider(engine, clock))
    with Session(engine) as s:  # notify_ready still ran: the ready email went out once
        assert len(s.scalars(select(Message).where(Message.to_addr == T1, Message.task_id == "A")).all()) == 1
    [ev] = events(engine, "step_failed")  # once per (step, error class), not every tick
    assert ev.after_json == '{"error": "RuntimeError"}' and "secret" not in (ev.reason or "")
    monkeypatch.undo()
    main.tick(engine, clock, settings(), 4, mailer=MockMailProvider(engine, clock))
    assert len(events(engine, "step_recovered")) == 1
    main.tick(engine, clock, settings(), 5, mailer=MockMailProvider(engine, clock))
    assert len(events(engine, "step_recovered")) == 1


def test_lease_single_holder_renew_expire_release(env):
    engine, _, _ = env
    now = utcnow_naive()
    assert acquire(engine, "a", 90, now)
    assert not acquire(engine, "b", 90, now + timedelta(seconds=30))  # a still alive
    assert acquire(engine, "a", 90, now + timedelta(seconds=60))  # renew
    assert not acquire(engine, "b", 90, now + timedelta(seconds=149))
    assert acquire(engine, "b", 90, now + timedelta(seconds=151))  # a stale: b takes over
    assert not acquire(engine, "a", 90, now + timedelta(seconds=152))
    release(engine, "b")
    assert acquire(engine, "a", 90)  # released: immediate takeover
    assert current_holder(engine)[0] == "a" and current_holder(engine)[2]


def test_lease_compare_and_swap_two_racers(env):
    """Both read the expired lease; only the first conditional update wins."""
    engine, _, _ = env
    now = utcnow_naive()
    acquire(engine, "old", 1, now - timedelta(minutes=5))
    import cutover.agent.lease as lease_mod

    real_session = lease_mod.Session
    snapshots = []

    class Racing(real_session):
        def get(self, *a, **k):
            row = super().get(*a, **k)
            snapshots.append(row.value if row else None)
            return row

    lease_mod.Session = Racing
    try:
        first = acquire(engine, "x", 90, now)
        # "y" decided from the same stale value it read before x committed
        with real_session(engine) as s, s.begin():
            from sqlalchemy import update

            from cutover.db import AppState
            res = s.execute(update(AppState).where(AppState.key == "agent_lease", AppState.value == snapshots[0])
                            .values(value="y-wins?"))
        assert first and res.rowcount == 0
    finally:
        lease_mod.Session = real_session
    assert current_holder(engine)[0] == "x"


def test_lease_uses_real_time_not_simulated(env, monkeypatch):
    """Time travel must never make the lease look expired."""
    engine, clock, _ = env
    assert acquire(engine, "a", 90)
    clock.dt = at(8, day=20)  # simulated +15 days
    assert not acquire(engine, "b", 90)


# --- the real run() loop: lease, standby, clean shutdown -------------------------------------


class _StopAfter:
    """Replaces threading.Event in run(): lets the loop run `n` waits, then stops it."""

    def __init__(self, n):
        self.n, self.waits = n, 0

    def is_set(self):
        return self.waits >= self.n

    def set(self):
        self.waits = self.n

    def wait(self, _timeout=None):
        self.waits += 1


@pytest.fixture
def run_env(tmp_path, monkeypatch):
    from cutover.config import get_settings

    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'run.db'}")
    monkeypatch.setenv("PLAN_PATH", str(tmp_path / "missing.xlsx"))
    monkeypatch.setattr(main.signal, "signal", lambda *a: None)  # not in the main thread under pytest
    get_settings.cache_clear()
    yield tmp_path
    get_settings.cache_clear()


def _heartbeats(path):
    from cutover.db import Heartbeat
    e = make_engine(f"sqlite:///{path / 'run.db'}")
    try:
        with Session(e) as s:
            return s.query(Heartbeat).count()
    finally:
        e.dispose()


def test_run_ticks_as_leader_then_releases_the_lease(run_env, monkeypatch):
    stopper = _StopAfter(3)
    monkeypatch.setattr(main.threading, "Event", lambda: stopper)
    main.run()
    assert _heartbeats(run_env) == 3
    e = make_engine(f"sqlite:///{run_env / 'run.db'}")
    assert current_holder(e)[2] is False  # released on shutdown: a replacement starts at once
    e.dispose()


def test_second_instance_stays_in_standby(run_env, monkeypatch):
    e = make_engine(f"sqlite:///{run_env / 'run.db'}")
    init_db(e)
    assert acquire(e, "the-other-agent", 3600)
    e.dispose()
    monkeypatch.setattr(main.threading, "Event", lambda: _StopAfter(3))
    main.run()
    assert _heartbeats(run_env) == 0  # never ticked: the other agent holds the lease
    e = make_engine(f"sqlite:///{run_env / 'run.db'}")
    assert current_holder(e)[0] == "the-other-agent"  # and its lease is untouched
    e.dispose()


def test_tick_exception_is_logged_and_the_loop_continues(run_env, monkeypatch):
    calls = []

    def bad_tick(*a, **k):
        calls.append(1)
        raise RuntimeError("database is locked")

    monkeypatch.setattr(main, "tick", bad_tick)
    monkeypatch.setattr(main.threading, "Event", lambda: _StopAfter(3))
    main.run()
    assert len(calls) == 3
