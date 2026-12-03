"""Phase 3b: OutboundGuard, one rule at a time, plus the flood cap (circuit breaker)."""

from datetime import datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from cutover.config import Settings
from cutover.db import (
    ChatPost,
    Event,
    Notification,
    Task,
    init_db,
    is_paused,
    make_engine,
    pause_cause,
    set_paused,
    utcnow_naive,
)
from cutover.engine.notifier import notify_ready
from cutover.engine.outbound_guard import OutboundGuard, Verdict
from plan_helpers import FixedClock, write_plan
from test_notifier import NOW, FakeRealProvider, OffsetClock, row

T1, T2 = "tester1@example.com", "tester2@example.com"
SIM = datetime(2026, 12, 5, 4, 30)


def settings(**kw) -> Settings:
    base = {"database_url": "sqlite://", "allowlist_emails": f"{T1},{T2}", "dry_run": False,
            "max_outbound_per_hour": 3}
    return Settings(**{**base, **kw})


@pytest.fixture
def engine(tmp_path):
    eng = make_engine(f"sqlite:///{tmp_path / 'g.sqlite'}")
    init_db(eng)
    yield eng
    eng.dispose()


def check(engine, *, cfg=None, clock=None, is_real=True, recipient=T1, existing_state=None) -> Verdict:
    with Session(engine) as s, s.begin():
        guard = OutboundGuard(cfg or settings(), clock or OffsetClock(NOW))
        return guard.check_reserve(s, is_real=is_real, recipient=recipient, existing_state=existing_state)


def add_sent(engine, n, *, provider="imap_smtp", state="sent", age=timedelta(minutes=5), chat=False):
    when = utcnow_naive() - age
    with Session(engine) as s, s.begin():
        for i in range(n):
            if chat:
                if s.get(Task, "CT") is None:
                    s.add(Task(task_id="CT", name="chat task", created_utc=when, updated_utc=when))
                    s.flush()
                s.add(ChatPost(task_id="CT", episode=i, kind="overdue_chat", members_json="[]", state=state,
                               provider=provider, sim_utc=when, created_utc=when, updated_utc=when))
            else:
                s.add(Notification(task_id=None, kind=f"k-{provider}-{state}-{age}", recipient=T1, sequence=i + 1,
                                   state=state, provider=provider, created_utc=when, updated_utc=when))


def test_all_rules_pass_sends(engine):
    d = check(engine)
    assert d.verdict == Verdict.SEND and d.allowed and d.reason is None


# --- allow-list -----------------------------------------------------------------------


@pytest.mark.parametrize("recipient", [T1, "TESTER1@Example.COM", "  tester1@example.com "])
def test_allowlist_exact_case_insensitive(engine, recipient):
    assert check(engine, recipient=recipient).allowed


@pytest.mark.parametrize("recipient", ["tester1@example.com.evil.com", "other@example.com", "xtester1@example.com",
                                       "tester1@sub.example.com"])
def test_allowlist_refuses_everything_else(engine, recipient):
    d = check(engine, recipient=recipient)
    assert d.verdict == Verdict.SKIP and "ALLOWLIST_EMAILS" in d.reason


@pytest.mark.parametrize("pattern", ["*@example.com", "@example.com", "example.com"])
def test_no_domain_wildcards(engine, pattern):
    d = check(engine, cfg=settings(allowlist_emails=pattern), recipient="anyone@example.com")
    assert d.verdict == Verdict.SKIP


def test_missing_recipient_is_refused(engine):
    assert check(engine, recipient="").verdict == Verdict.SKIP
    assert check(engine, recipient=None).verdict == Verdict.SKIP


def test_allowlist_applies_to_the_mock_too(engine):
    assert check(engine, is_real=False, recipient="other@example.com").verdict == Verdict.SKIP


# --- DRY_RUN, pause, clock offset ---------------------------------------------------------


def test_dry_run_sends_nothing(engine):
    d = check(engine, cfg=settings(dry_run=True))
    assert d.verdict == Verdict.DRY_RUN and "DRY_RUN" in d.reason


def test_paused_refuses_every_provider(engine):
    with Session(engine) as s, s.begin():
        set_paused(s, True, actor="m", reason="stop", sim_utc=SIM)
    assert check(engine).verdict == Verdict.PAUSED
    assert check(engine, is_real=False).verdict == Verdict.PAUSED


def test_simulated_clock_offset_blocks_real_mail(engine):
    d = check(engine, clock=OffsetClock(NOW, timedelta(minutes=1)))
    assert d.verdict == Verdict.SKIP and "clock offset" in d.reason


def test_mock_is_exempt_from_dry_run_offset_and_cap(engine):
    add_sent(engine, 10)
    d = check(engine, is_real=False, cfg=settings(dry_run=True), clock=OffsetClock(NOW, timedelta(hours=2)))
    assert d.verdict == Verdict.SEND


def test_plain_clock_without_offset_method_counts_as_real_time(engine):
    assert check(engine, clock=FixedClock(NOW)).allowed


# --- idempotency --------------------------------------------------------------------------


@pytest.mark.parametrize("state", ["reserved", "sent", "failed"])
def test_existing_notification_key_is_a_duplicate(engine, state):
    with Session(engine) as s, s.begin():
        set_paused(s, True, actor="m", reason="stop", sim_utc=SIM)  # duplicate wins over everything
    assert check(engine, existing_state=state).verdict == Verdict.DUPLICATE


@pytest.mark.parametrize("state", ["skipped", "dry_run", None])
def test_skipped_or_dry_run_keys_may_upgrade(engine, state):
    assert check(engine, existing_state=state).allowed


# --- hourly cap -------------------------------------------------------------------------


def test_cap_counts_real_mail_and_chat_in_the_last_hour_only(engine):
    add_sent(engine, 1)
    add_sent(engine, 1, state="reserved")          # in flight counts
    add_sent(engine, 5, provider="mock")           # the mock never counts
    add_sent(engine, 5, state="dry_run")           # nothing was sent
    add_sent(engine, 5, age=timedelta(hours=2))    # older than an hour
    assert check(engine).allowed                   # 2 of 3
    add_sent(engine, 1, chat=True)                 # real chat post shares the budget
    d = check(engine)
    assert d.verdict == Verdict.TRIP and d.auto_pause and "MAX_OUTBOUND_PER_HOUR=3" in d.reason


def test_zero_cap_trips_immediately(engine):
    assert check(engine, cfg=settings(max_outbound_per_hour=0)).verdict == Verdict.TRIP


def test_trip_pauses_audits_and_marks_the_banner(engine):
    with Session(engine) as s, s.begin():
        OutboundGuard(settings(), FixedClock(NOW)).trip(s, "circuit breaker: test", actor="agent", sim_utc=SIM)
    with Session(engine) as s:
        assert is_paused(s) and pause_cause(s) == "circuit_breaker"
        types = [e.event_type for e in s.scalars(select(Event).order_by(Event.id))]
        assert types == ["circuit_breaker_tripped", "pause_on"]
    with Session(engine) as s, s.begin():  # the Cutover Manager resumes: banner gone
        set_paused(s, False, actor="manager", reason="checked", sim_utc=SIM)
    with Session(engine) as s:
        assert not is_paused(s) and pause_cause(s) is None


def test_manual_pause_has_no_breaker_banner(engine):
    with Session(engine) as s, s.begin():
        set_paused(s, True, actor="manager", reason="break", sim_utc=SIM)
    with Session(engine) as s:
        assert is_paused(s) and pause_cause(s) is None


# --- check_at_send -------------------------------------------------------------------------


def at_send(engine, *, cfg=None, clock=None, recipients=(T1,), is_real=True):
    with Session(engine) as s, s.begin():
        return OutboundGuard(cfg or settings(), clock or OffsetClock(NOW)).check_at_send(
            s, is_real=is_real, recipients=list(recipients))


def test_check_at_send(engine):
    assert at_send(engine) is None
    assert "ALLOWLIST" in at_send(engine, recipients=(T1, "x@example.com"))
    assert "DRY_RUN" in at_send(engine, cfg=settings(dry_run=True))
    assert "clock" in at_send(engine, clock=OffsetClock(NOW, timedelta(seconds=1)))
    assert at_send(engine, cfg=settings(dry_run=True), is_real=False) is None
    with Session(engine) as s, s.begin():
        set_paused(s, True, actor="m", reason="stop", sim_utc=SIM)
    assert "pause" in at_send(engine)


# --- flood: the circuit breaker end to end -------------------------------------------------------


def test_flood_trips_the_breaker_once_and_stays_paused(tmp_path):
    from cutover.adapters.plan_excel import ExcelPlanSource
    from cutover.engine.plan_store import run_import

    rows = [row(f"F{i}", f"Flood {i}", T1, start=datetime(2026, 12, 5)) for i in range(6)]
    path = write_plan(tmp_path / "flood.xlsx", rows)
    eng = make_engine(f"sqlite:///{tmp_path / 'flood.sqlite'}")
    init_db(eng)
    cfg = settings(max_outbound_per_hour=2)
    run_import(eng, ExcelPlanSource(path), cfg, FixedClock(NOW), actor="test")
    fake = FakeRealProvider()

    rep = notify_ready(eng, fake, cfg, OffsetClock(NOW))
    assert len(fake.sent) == 2 and rep.auto_paused
    rep2 = notify_ready(eng, fake, cfg, OffsetClock(NOW))  # e.g. after a restart: still paused
    assert len(fake.sent) == 2 and rep2.paused
    with Session(eng) as s:
        assert is_paused(s) and pause_cause(s) == "circuit_breaker"
        trips = list(s.scalars(select(Event).where(Event.event_type == "circuit_breaker_tripped")))
        assert len(trips) == 1 and "MAX_OUTBOUND_PER_HOUR=2" in trips[0].reason
    eng.dispose()
