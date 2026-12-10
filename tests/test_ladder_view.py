"""Per-task follow-up ladder view (ui/ladder_view.py + ui/ladder_panel.py): read-only, role-scoped.

Pure tests build the view from FollowupFacts and stored-step stand-ins; AppTest tests render the
Dashboard section with the small chat_helpers plan (several people, streams and overdue tasks).
"""

from dataclasses import replace
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import streamlit as st
from sqlalchemy.orm import Session
from streamlit.testing.v1 import AppTest

from chat_helpers import T1, T2, T3, build
from cutover.config import Settings, get_settings
from cutover.db import set_paused
from cutover.engine.access import AccessError, Principal, Role
from cutover.engine.followups import DoneStep, FollowupFacts
from cutover.engine.queries import TaskRow, snapshot
from cutover.engine.task_repo import override_status
from cutover.ui.ladder_view import (
    DONE,
    HELD,
    NEXT,
    PENDING,
    SKIPPED,
    FiredStep,
    build_ladder,
    load_ladder,
    overdue_options,
)
from ui_helpers import as_viewer, ladder_states

IST = ZoneInfo("Asia/Kolkata")
VIEWS = Path(__file__).resolve().parents[1] / "src" / "cutover" / "ui" / "views"
P, B, MGR, LEAD, BOSS = "p@example.com", "b@example.com", "m@example.com", "lead@example.com", "boss@example.com"
LABELS = ["Reminder 1", "Reminder 2", "Backup", "Workstream Lead", "Cutover Manager", "Leadership"]


def at(h, m=0):
    return datetime(2026, 12, 5, h, m, tzinfo=IST)


def settings(**kw) -> Settings:
    kw.setdefault("cutover_manager_email", MGR)
    kw.setdefault("timezone", "Asia/Kolkata")
    return Settings(database_url="sqlite://", **kw)  # defaults: 20 / 30 / 2 / 30


def facts(**kw) -> FollowupFacts:
    base = dict(task_id="T1", status="Ready - Notified", planned_end=at(10), notified_at=at(8), primary_email=P,
                backup_email=B, stream="Basis", lead_emails=(LEAD,), leadership_emails=(BOSS,))
    base.update(kw)
    return FollowupFacts(**base)


def task_row(task_id="T1", *, overdue=True, late=60, **kw) -> TaskRow:
    base = dict(task_id=task_id, name=f"Task {task_id}", phase=None, stream="Basis", system=None,
                status="Ready - Notified", group="in_progress", primary_email=P, backup_email=B, planned_start=None,
                planned_end=at(10), actual_end=None, critical=False, overdue=overdue, minutes_late=late if overdue else 0,
                blockers=(), last_comment=None, status_reason=None, ladder_stage=None, next_followup=None,
                next_followup_at=None)
    base.update(kw)
    return TaskRow(**base)


def fired(step, number, when, recipient, outcome="sent", reason=None, note=None) -> FiredStep:
    return FiredStep(step, number, when, recipient, outcome, reason, note)


def with_done(f: FollowupFacts, done) -> FollowupFacts:
    """load_facts() fills facts.done from the same followups rows load_ladder() reads."""
    return replace(f, done=tuple(DoneStep(x.step, x.number, x.fired_at, x.outcome) for x in done))


def view(f=None, done=(), now=at(11), paused=False, show=True, s=None):
    f = with_done(f or facts(), done)
    return build_ladder(task_row(), f, list(done), s or settings(), now, paused=paused, show_addresses=show)


def states(v):
    return {x.label: x.state for x in v.steps}


# --- pure -----------------------------------------------------------------------------------


def test_options_are_only_overdue_tasks_worst_first():
    rows = [task_row("A", late=10), task_row("B", overdue=False), task_row("C", late=90), task_row("D", late=10)]
    assert [r.task_id for r in overdue_options(rows)] == ["C", "A", "D"]
    assert overdue_options([task_row("X", overdue=False)]) == []


def test_steps_in_order_next_then_pending():
    v = view(now=at(10, 5))
    assert [x.label for x in v.steps] == LABELS
    assert states(v) == {"Reminder 1": NEXT, **{k: PENDING for k in LABELS[1:]}}
    assert v.steps[0].when == at(10, 20) and v.steps[1].when == at(10, 50)
    assert v.steps[0].who == P and "due now" not in v.steps[0].note
    assert v.reply_delayed is False and v.reply_note == "No"


def test_done_step_shows_time_in_configured_zone_and_recipient():
    ny = settings(timezone="America/New_York")
    done = [fired("reminder", 1, at(10, 20), P)]
    v = build_ladder(task_row(), with_done(facts(), done), done, ny, at(10, 30), paused=False, show_addresses=True)
    step = v.steps[0]
    assert step.state == DONE and step.who == P
    assert step.when.tzinfo.key == "America/New_York" and step.when == at(10, 20)
    assert v.steps[1].state == NEXT


def test_escalation_recipients_hidden_from_non_coordinators():
    done = [fired("reminder", 1, at(10, 20), P), fired("reminder", 2, at(10, 50), P),
            fired("backup", 1, at(11, 20), B), fired("workstream_lead", 1, at(11, 50), LEAD),
            fired("manager", 1, at(12, 20), f"{MGR}, x@example.com")]
    f = facts(done=())
    coordinator = view(f, done, now=at(12, 30), show=True)
    other = view(f, done, now=at(12, 30), show=False)
    who = {x.label: x.who for x in other.steps}
    assert who["Reminder 1"] == P and who["Backup"] == B  # primary / backup stay visible
    assert who["Workstream Lead"] == "Workstream Lead (1 person)"
    assert who["Cutover Manager"] == "Cutover Manager (2 people)"
    assert who["Leadership"] == "Leadership (1 person)"  # the Next step too
    assert {x.label: x.who for x in coordinator.steps}["Leadership"] == BOSS


def test_skipped_steps_show_the_reason():
    done = [fired("reminder", 1, at(10, 20), P), fired("reminder", 2, at(10, 50), P),
            fired("backup", 1, at(11, 20), None, "no_backup", "overdue after reminders: no backup assignee in the plan"),
            fired("workstream_lead", 1, at(11, 20), LEAD, "skipped", "x", note="not allow-listed: l***@example.com")]
    v = view(facts(backup_email=None), done, now=at(11, 30))
    by = {x.label: x for x in v.steps}
    assert by["Backup"].state == SKIPPED and "no backup assignee" in by["Backup"].note and by["Backup"].who is None
    assert by["Workstream Lead"].state == SKIPPED and "not allow-listed" in by["Workstream Lead"].note
    assert by["Cutover Manager"].state == NEXT


def test_future_step_without_contact_is_pending_will_be_skipped():
    v = view(facts(leadership_emails=()), now=at(10, 5))
    lead = {x.label: x for x in v.steps}["Leadership"]
    assert lead.state == PENDING and "will be skipped" in lead.note and "Leadership" in lead.note


def test_paused_holds_every_step_not_yet_fired():
    done = [fired("reminder", 1, at(10, 20), P)]
    v = view(facts(), done, now=at(10, 30), paused=True)
    assert states(v) == {"Reminder 1": DONE, **{k: HELD for k in LABELS[1:]}}
    assert all("Global pause is on" in x.note for x in v.steps[1:])
    assert v.steps[1].when == at(10, 50)  # the time it would otherwise have


def test_reply_delay_reported():
    f = facts(last_reply_at=at(10, 40))
    v = view(f, [fired("reminder", 1, at(10, 20), P)], now=at(10, 45))
    assert v.reply_delayed and v.reply_note.startswith("Yes") and "Reminder 2" in v.reply_note
    assert v.steps[1].state == NEXT and v.steps[1].when == at(11, 10)  # pushed from 10:50


def test_ineligible_overdue_task_has_unknown_times():
    v = view(facts(status="Blocked"), now=at(11))
    assert all(x.state == PENDING and x.when is None for x in v.steps)
    assert "status is 'Blocked'" in v.steps[0].note


# --- with the database and the page ----------------------------------------------------------


@pytest.fixture
def ui(tmp_path, monkeypatch):
    engine, ro, clock, plan = build(tmp_path)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'db.sqlite'}")
    monkeypatch.setenv("ALLOWLIST_EMAILS", f"{T1},{T2},{T3}")
    monkeypatch.setenv("CUTOVER_MANAGER_EMAIL", T2)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    get_settings.cache_clear()
    st.cache_resource.clear()
    yield engine, ro, clock, plan
    engine.dispose()
    ro.dispose()
    get_settings.cache_clear()
    st.cache_resource.clear()


def _dashboard(role, **who) -> AppTest:
    at_ = as_viewer(AppTest.from_file(str(VIEWS / "dashboard.py"), default_timeout=30), role, **who).run()
    assert not at_.exception
    return at_


def _ladder_box(at_):
    return [x for x in at_.selectbox if x.key == "ladder_task_dash"]


def _ladder_label(at_) -> str:
    return next(e.label for e in at_.expander if e.label.startswith("**Follow-up ladder**"))


def _expected_overdue(ro, principal) -> list[str]:
    from cutover.clock import SimulatedClock

    s_ = get_settings()
    with Session(ro) as s:
        now = SimulatedClock(ro, s_.tz).now()
        return [r.task_id for r in overdue_options(snapshot(s, principal, now, s_).rows)]


def test_dropdown_lists_only_overdue_tasks(ui):
    engine, ro, clock, plan = ui
    override_status(engine, None, "D", "Completed", "done early", actor="test", clock=clock, settings=settings())
    at_ = _dashboard("Leadership")
    box = _ladder_box(at_)
    assert len(box) == 1
    expected = _expected_overdue(ro, Principal(Role.LEADERSHIP))
    assert [o.split(" · ")[0] for o in box[0].options] == expected and "D" not in expected
    assert f"({len(expected)})" in _ladder_label(at_)  # header counts overdue tasks, not all tasks
    assert set(ladder_states(at_)) == set(LABELS)


def test_dropdown_is_scoped_to_the_viewer(ui):
    _, ro, _, _ = ui
    at_ = _dashboard("Assignee", email=T1)
    expected = _expected_overdue(ro, Principal(Role.ASSIGNEE, email=T1))
    assert expected and set(expected) <= {"A", "C"}  # T1 is primary of A, backup of C
    assert [o.split(" · ")[0] for o in _ladder_box(at_)[0].options] == expected
    at_ = _dashboard("Workstream Lead", stream="HR")
    assert [o.split(" · ")[0] for o in _ladder_box(at_)[0].options] == ["E"]


def test_load_ladder_refuses_task_outside_scope(ui):
    _, ro, _, _ = ui
    s_ = get_settings()
    with Session(ro) as s:
        rows = snapshot(s, Principal(Role.CUTOVER_MANAGER), datetime.now(IST), s_).rows
        hidden = next(r for r in rows if r.task_id == "E")
        with pytest.raises(AccessError):
            load_ladder(s, Principal(Role.ASSIGNEE, email=T1), hidden, datetime.now(IST), s_, paused=False)


def test_no_overdue_tasks_shows_one_message(ui):
    engine, _, clock, _ = ui
    for tid in ("A", "C"):  # every task T1 may see
        override_status(engine, None, tid, "Completed", "done", actor="test", clock=clock, settings=settings())
    at_ = _dashboard("Assignee", email=T1)
    assert not _ladder_box(at_) and not ladder_states(at_)
    assert any(c.value == "No overdue tasks in your view." for c in at_.caption)
    assert "(0)" in _ladder_label(at_)


def test_paused_state_shows_held(ui):
    engine, _, clock, _ = ui
    with Session(engine) as s, s.begin():
        set_paused(s, True, actor="test", reason="war room", sim_utc=clock.now().replace(tzinfo=None))
    at_ = _dashboard("Leadership")
    states_ = ladder_states(at_)
    assert HELD in states_.values() and NEXT not in states_.values()
    assert any("Global pause is on" in w.value for w in at_.warning)
