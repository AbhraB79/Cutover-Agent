"""Guard for REAL sends (golden rule 6): allow-list, pause, zero clock offset, hourly cap."""

from datetime import timedelta

from cutover.config import Settings
from cutover.engine.send_guard import check_real_send

S = Settings(database_url="sqlite://", allowlist_emails="tester1@example.com", max_outbound_per_hour=3, dry_run=False)


def check(recipient="tester1@example.com", settings=S, paused=False, offset=timedelta(0), sent=0):
    return check_real_send(recipient, settings=settings, paused=paused, clock_offset=offset, sent_last_hour=sent)


def test_all_conditions_met():
    d = check()
    assert d.allowed and d.reason is None and not d.auto_pause


def test_allowlist_exact_case_insensitive():
    assert check("TESTER1@example.com").allowed
    d = check("tester1@example.com.evil.com")
    assert not d.allowed and "ALLOWLIST" in d.reason
    assert not check("other@example.com").allowed


def test_paused():
    d = check(paused=True)
    assert not d.allowed and "pause" in d.reason


def test_clock_offset_must_be_zero():
    d = check(offset=timedelta(minutes=1))
    assert not d.allowed and "clock" in d.reason and not d.auto_pause


def test_dry_run_blocks():
    d = check(settings=S.model_copy(update={"dry_run": True}))
    assert not d.allowed and "DRY_RUN" in d.reason


def test_hourly_cap_auto_pauses():
    assert check(sent=2).allowed
    d = check(sent=3)
    assert not d.allowed and d.auto_pause and "MAX_OUTBOUND_PER_HOUR" in d.reason


def test_zero_cap_allows_nothing():
    d = check(settings=S.model_copy(update={"max_outbound_per_hour": 0}))
    assert not d.allowed and d.auto_pause
