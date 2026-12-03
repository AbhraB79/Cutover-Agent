"""FR-05 / FR-04 / FR-11 follow-up ladder: the pure schedule (engine.followups.next_step)."""

from dataclasses import replace
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from cutover.config import Settings
from cutover.engine.followups import (
    BACKUP,
    LEADERSHIP,
    MANAGER,
    REMINDER,
    WORKSTREAM_LEAD,
    DoneStep,
    FollowupFacts,
    ineligible_reason,
    next_step,
    projected_ladder,
)

IST = ZoneInfo("Asia/Kolkata")
P, B, MGR = "p@example.com", "b@example.com", "m@example.com"
LEAD, BOSS = "lead@example.com", "boss@example.com"


def at(h, m=0, day=5):
    return datetime(2026, 12, day, h, m, tzinfo=IST)


def settings(**kw) -> Settings:
    kw.setdefault("cutover_manager_email", MGR)
    return Settings(database_url="sqlite://", **kw)  # defaults: 20 / 30 / 2 / 30


def facts(**kw) -> FollowupFacts:
    base = dict(task_id="T1", status="Ready - Notified", planned_end=at(10), notified_at=at(8),
                primary_email=P, backup_email=B, stream="Basis", lead_emails=(LEAD,), leadership_emails=(BOSS,))
    base.update(kw)
    return FollowupFacts(**base)


def fire(f: FollowupFacts, now, s=None, outcome="sent") -> tuple[FollowupFacts, object]:
    """Ask for the next step at `now`; if one is due, record it as fired at `now`."""
    step = next_step(f, now, s or settings())
    if step is None:
        return f, None
    done = (*f.done, DoneStep(step.step, step.number, now, outcome))
    return replace(f, done=done), step


def test_default_timeline():
    f = facts()
    assert next_step(f, at(10, 19), settings()) is None  # within grace
    f, s1 = fire(f, at(10, 20))
    assert (s1.step, s1.number, s1.due_at, s1.recipient) == (REMINDER, 1, at(10, 20), P)
    assert next_step(f, at(10, 49), settings()) is None
    f, s2 = fire(f, at(10, 50))
    assert (s2.step, s2.number, s2.recipient) == (REMINDER, 2, P)
    f, s3 = fire(f, at(11, 20))
    assert (s3.step, s3.recipient) == (BACKUP, B)
    assert next_step(f, at(11, 49), settings()) is None
    f, s4 = fire(f, at(11, 50))
    assert (s4.step, s4.recipient, s4.due_at) == (WORKSTREAM_LEAD, LEAD, at(11, 50))
    assert next_step(f, at(12, 19), settings()) is None
    f, s5 = fire(f, at(12, 20))
    assert (s5.step, s5.recipients, s5.due_at) == (MANAGER, (MGR,), at(12, 20))
    f, s6 = fire(f, at(12, 50))
    assert (s6.step, s6.recipients, s6.due_at) == (LEADERSHIP, (BOSS,), at(12, 50))
    assert "Leadership" in s6.reason
    assert next_step(f, at(23), settings()) is None  # ladder finished: status unchanged, nothing more


def test_not_overdue_means_nothing():
    assert next_step(facts(planned_end=at(12)), at(11), settings()) is None


def test_anchor_is_notify_time_when_notified_after_planned_end():
    f = facts(planned_end=at(9), notified_at=at(10))
    assert next_step(f, at(10, 19), settings()) is None
    assert next_step(f, at(10, 20), settings()).due_at == at(10, 20)


@pytest.mark.parametrize("change,why", [
    ({"status": "Blocked"}, "status"),
    ({"status": "On Hold - Manager"}, "status"),
    ({"status": "Completed"}, "status"),
    ({"status": "Not Started"}, "status"),
    ({"planned_end": None}, "no planned end"),
    ({"notified_at": None}, "not notified"),
    ({"removed": True}, "removed"),
    ({"quarantined": True}, "quarantined"),
])
def test_ineligible_tasks_get_nothing(change, why):
    f = facts(**change)
    assert why in ineligible_reason(f)
    assert next_step(f, at(23), settings()) is None


def test_in_progress_is_eligible():
    assert ineligible_reason(facts(status="In Progress")) is None
    assert next_step(facts(status="in progress "), at(10, 20), settings()).step == REMINDER


def test_long_jump_fires_one_step_only_and_spacing_restarts():
    f, s1 = fire(facts(), at(23))  # e.g. "+1 day": everything overdue
    assert (s1.step, s1.number) == (REMINDER, 1)
    assert next_step(f, at(23), settings()) is None  # next one needs its interval again
    assert next_step(f, at(23, 30), settings()).number == 2


def test_max_reminders_zero_goes_straight_to_backup():
    f, s1 = fire(facts(), at(10, 20), settings(max_reminders=0))
    assert (s1.step, s1.recipient) == (BACKUP, B)


def test_max_reminders_three():
    s = settings(max_reminders=3)
    f = facts()
    steps = []
    for t in (at(10, 20), at(10, 50), at(11, 20), at(11, 50), at(12, 20), at(12, 50), at(13, 20)):
        f, st = fire(f, t, s)
        steps.append((st.step, st.number))
    assert steps == [(REMINDER, 1), (REMINDER, 2), (REMINDER, 3), (BACKUP, 1), (WORKSTREAM_LEAD, 1), (MANAGER, 1),
                     (LEADERSHIP, 1)]


@pytest.mark.parametrize("backup", [None, "", P, "P@Example.com"])
def test_no_backup_backup_step_has_no_recipient_and_lead_follows_at_once(backup):
    f = facts(backup_email=backup)
    f, _ = fire(f, at(10, 20))
    f, _ = fire(f, at(10, 50))
    f, sb = fire(f, at(11, 20), outcome="no_backup")
    assert sb.step == BACKUP and sb.recipient is None and sb.recipients == () and "no backup" in sb.reason
    sm = next_step(f, at(11, 20), settings())  # same tick
    assert (sm.step, sm.due_at) == (WORKSTREAM_LEAD, at(11, 20))


@pytest.mark.parametrize("outcome", ["skipped", "failed"])
def test_undelivered_escalation_goes_up_a_level_at_once(outcome):
    f = facts()
    for t in (at(10, 20), at(10, 50)):
        f, _ = fire(f, t)
    f, _ = fire(f, at(11, 20), outcome=outcome)
    assert next_step(f, at(11, 20), settings()).step == WORKSTREAM_LEAD
    f, _ = fire(f, at(11, 20), outcome=outcome)
    assert next_step(f, at(11, 20), settings()).step == MANAGER
    f, _ = fire(f, at(11, 20), outcome=outcome)
    assert next_step(f, at(11, 20), settings()).step == LEADERSHIP


def test_undelivered_reminder_does_not_skip_ahead():
    f, _ = fire(facts(), at(10, 20), outcome="skipped")
    assert next_step(f, at(10, 20), settings()) is None
    assert next_step(f, at(10, 50), settings()).number == 2


def test_assignee_reply_delays_next_step():
    f, _ = fire(facts(), at(10, 20))
    f = replace(f, last_reply_at=at(10, 40))  # "working on it"
    assert next_step(f, at(10, 50), settings()) is None
    assert next_step(f, at(11, 10), settings()).due_at == at(11, 10)


def test_reply_before_overdue_does_not_move_first_reminder_earlier_or_later():
    f = facts(last_reply_at=at(9))
    assert next_step(f, at(10, 20), settings()).due_at == at(10, 20)


def test_manager_without_address_is_due_with_nobody_to_contact():
    f = facts()
    for t in (at(10, 20), at(10, 50), at(11, 20), at(11, 50)):
        f, _ = fire(f, t)
    s = next_step(f, at(12, 20), settings(cutover_manager_email=""))
    assert s.step == MANAGER and s.recipients == () and "CUTOVER_MANAGER_EMAIL" in s.reason


def test_cutover_managers_from_people_join_the_setting_without_duplicates():
    f = facts(manager_emails=("cm2@example.com", MGR))
    for t in (at(10, 20), at(10, 50), at(11, 20), at(11, 50)):
        f, _ = fire(f, t)
    assert next_step(f, at(12, 20), settings()).recipients == (MGR, "cm2@example.com")


def test_no_workstream_lead_means_no_contact_and_manager_at_once():
    f = facts(lead_emails=(), stream="PMO")
    for t in (at(10, 20), at(10, 50), at(11, 20)):
        f, _ = fire(f, t)
    s = next_step(f, at(11, 50), settings())
    assert (s.step, s.recipients) == (WORKSTREAM_LEAD, ()) and "stream 'PMO'" in s.reason
    f, _ = fire(f, at(11, 50), outcome="no_contact")
    assert (next_step(f, at(11, 50), settings()).step) == MANAGER
    ladder = projected_ladder(facts(lead_emails=()), settings())
    when = {p.step: p.when for p in ladder}
    assert when[MANAGER] == when[WORKSTREAM_LEAD] == at(11, 50) and when[LEADERSHIP] == at(12, 20)


def test_several_leads_all_get_the_step():
    f = facts(lead_emails=(LEAD, "lead2@example.com"))
    for t in (at(10, 20), at(10, 50), at(11, 20)):
        f, _ = fire(f, t)
    s = next_step(f, at(11, 50), settings())
    assert s.recipients == (LEAD, "lead2@example.com") and s.recipient == f"{LEAD}, lead2@example.com"


def test_no_leadership_is_no_contact_and_ladder_ends():
    f = facts(leadership_emails=())
    for t in (at(10, 20), at(10, 50), at(11, 20), at(11, 50), at(12, 20)):
        f, _ = fire(f, t)
    s = next_step(f, at(12, 50), settings())
    assert (s.step, s.recipients) == (LEADERSHIP, ()) and "Leadership" in s.reason
    f, _ = fire(f, at(12, 50), outcome="no_contact")
    assert next_step(f, at(23), settings()) is None


def test_escalation_step_min_spaces_the_levels_above_backup():
    s = settings(escalation_step_min=45)
    f = facts()
    for t in (at(10, 20), at(10, 50), at(11, 20)):  # reminders + backup keep the reminder interval
        f, _ = fire(f, t, s)
    assert next_step(f, at(12, 4), s) is None
    f, st = fire(f, at(12, 5), s)
    assert st.step == WORKSTREAM_LEAD
    assert next_step(f, at(12, 50), s).step == MANAGER


def test_reply_delays_escalation_steps_too():
    f = facts()
    for t in (at(10, 20), at(10, 50), at(11, 20)):
        f, _ = fire(f, t)
    f = replace(f, last_reply_at=at(11, 40))  # "still working on it"
    assert next_step(f, at(11, 50), settings()) is None
    assert next_step(f, at(12, 10), settings()).step == WORKSTREAM_LEAD


def test_projected_ladder():
    f, _ = fire(facts(), at(10, 20))
    ladder = projected_ladder(f, settings())
    assert [(p.step, p.number, p.state) for p in ladder] == [
        (REMINDER, 1, "done"), (REMINDER, 2, "next"), (BACKUP, 1, "later"), (WORKSTREAM_LEAD, 1, "later"),
        (MANAGER, 1, "later"), (LEADERSHIP, 1, "later")]
    assert [p.when for p in ladder] == [at(10, 20), at(10, 50), at(11, 20), at(11, 50), at(12, 20), at(12, 50)]
    assert ladder[0].outcome == "sent"
    assert projected_ladder(facts(status="Blocked"), settings()) == []


def test_projected_ladder_before_any_step_uses_grace():
    ladder = projected_ladder(facts(), settings(max_reminders=1))
    assert [p.when for p in ladder] == [at(10, 20), at(10, 50), at(11, 20), at(11, 50), at(12, 20)]
    assert timedelta(minutes=30) == ladder[2].when - ladder[1].when


def test_new_episode_counts_from_the_override():
    f = facts(episode=1, episode_started_at=at(11))  # manager override at 11:00, task still open
    assert next_step(f, at(11, 19), settings()) is None
    assert next_step(f, at(11, 20), settings()).due_at == at(11, 20)
