"""FR-03 notifier: one email per ready task, idempotent, allow-listed, pause-aware."""

import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from cutover.adapters.mail_base import InboundEmail, MailProvider, OutboundEmail
from cutover.adapters.mail_mock import MockMailProvider
from cutover.adapters.plan_excel import ExcelPlanSource
from cutover.config import Settings
from cutover.db import Event, Message, Notification, Task, init_db, is_paused, make_engine, set_paused
from cutover.engine.notifier import notify_ready, resend_notification
from cutover.engine.plan_store import run_import
from cutover.engine.status import COMPLETED, NOT_STARTED, READY_NOTIFIED
from cutover.engine.task_repo import set_task_status
from plan_helpers import FixedClock, write_plan

IST = ZoneInfo("Asia/Kolkata")
NOW = datetime(2026, 12, 5, 10, 0, tzinfo=IST)
T1, T2, OUTSIDER = "tester1@example.com", "tester2@example.com", "outsider@example.com"


def base_settings(**kw) -> Settings:
    return Settings(database_url="sqlite://", allowlist_emails=f"{T1},{T2}", **kw)


class OffsetClock(FixedClock):
    """FixedClock that also reports a simulated-clock offset (like SimulatedClock)."""

    def __init__(self, dt, offset=timedelta(0)):
        super().__init__(dt)
        self._offset = offset

    def offset(self):
        return self._offset


class FakeRealProvider(MailProvider):
    """Stands in for SMTP: is_real=True, records instead of delivering."""

    name = "fake"
    is_real = True

    def __init__(self):
        self.sent: list[OutboundEmail] = []

    def send(self, email: OutboundEmail) -> str:
        self.sent.append(email)
        return f"<fake-{len(self.sent)}@test>"

    def fetch_new(self) -> list[InboundEmail]:
        return []


class CrashingProvider(MockMailProvider):
    """Simulates the process dying in the middle of a send."""

    def send(self, email):
        raise SystemExit("container killed")


class FailingProvider(MockMailProvider):
    def send(self, email):
        raise ConnectionError("SMTP down")


def row(task_id, name, email=None, preds=None, start=None, comments=None):
    return {"Task ID": task_id, "Task Name": name, "System Details": "S4 PNE", "Cutover Phase": "Tech Cutover",
            "Stream": "Basis", "Primary Email": email, "Assigned To": "Asha" if email else None,
            "Predecessors": preds, "Start Date": start, "Start Time": "08:00" if start else None,
            "Duration": "2h", "Comments": comments}


@pytest.fixture
def engine(tmp_path):
    path = write_plan(tmp_path / "p.xlsx", [
        row("A", "Open client", T1, start=datetime(2026, 12, 5), comments="Coordinate with Basis"),
        row("B", "Load data", T1, preds="A"),
        row("C", "Outsider task", OUTSIDER),
        row("D", "Nobody's task"),
        row("E", "Later task", T2, start=datetime(2026, 12, 6)),
    ])
    eng = make_engine(f"sqlite:///{tmp_path / 'db.sqlite'}")
    init_db(eng)
    run_import(eng, ExcelPlanSource(path), base_settings(), FixedClock(NOW), actor="test")
    yield eng
    eng.dispose()


def run(engine, settings=None, provider=None, clock=None):
    clock = clock or FixedClock(NOW)
    provider = provider or MockMailProvider(engine, clock)
    return notify_ready(engine, provider, settings or base_settings(), clock)


def count(engine, model, *where):
    with Session(engine) as s:
        return s.scalar(select(func.count()).select_from(model).where(*where))


def notif(engine, task_id):
    with Session(engine) as s:
        return s.scalars(select(Notification).where(Notification.task_id == task_id)).one_or_none()


def events(engine, event_type):
    with Session(engine) as s:
        return list(s.scalars(select(Event).where(Event.event_type == event_type).order_by(Event.id)))


# --- happy path ----------------------------------------------------------------


def test_sends_one_email_per_ready_task(engine):
    rep = run(engine)
    assert rep.sent == ["A"]
    assert [t for t, _ in rep.skipped] == ["C"]
    with Session(engine) as s:
        msg = s.scalars(select(Message).where(Message.direction == "out")).one()
        assert msg.to_addr == T1 and msg.task_id == "A"
        assert msg.subject == "[PoC] [CUT:A] Action required: Open client"
        assert s.get(Task, "A").status == READY_NOTIFIED
        assert s.get(Task, "B").status == NOT_STARTED  # waits on A
        assert s.get(Task, "E").status == NOT_STARTED  # start tomorrow
    n = notif(engine, "A")
    assert (n.kind, n.recipient, n.sequence, n.state, n.provider) == ("ready", T1, 1, "sent", "mock")
    assert n.message_id == msg.message_id
    sent_ev = events(engine, "notification_sent")
    assert [e.entity_id for e in sent_ev] == ["A"] and sent_ev[0].actor == "agent"
    st = events(engine, "task_status_changed")
    assert json.loads(st[0].before_json) == {"status": NOT_STARTED}
    assert json.loads(st[0].after_json) == {"status": READY_NOTIFIED}


def test_email_body_contents(engine):
    run(engine)
    with Session(engine) as s:
        body = s.scalars(select(Message)).one().body
    for text in ["A", "Open client", "S4 PNE", "Tech Cutover", "Basis", "2026-12-05 08:00", "2026-12-05 10:00",
                 "Coordinate with Basis", "DONE", "BLOCKED", "UNAVAILABLE", "[CUT:A]", "one task per email"]:
        assert text.lower() in body.lower(), text


def test_body_lists_completed_predecessors(engine):
    run(engine)
    with Session(engine) as s, s.begin():
        set_task_status(s, "A", COMPLETED, "done", actor="m", clock=FixedClock(NOW), settings=base_settings())
    rep = run(engine)
    assert rep.sent == ["B"]
    with Session(engine) as s:
        body = s.scalars(select(Message).where(Message.task_id == "B")).one().body
    assert "A - Open client" in body


def test_no_duplicate_on_second_run(engine):
    run(engine)
    before_events = count(engine, Event)
    rep = run(engine)
    assert rep.sent == [] and rep.skipped == []
    assert count(engine, Message) == 1 and count(engine, Notification) == 2  # A sent, C skipped
    assert count(engine, Event) == before_events


def test_no_duplicate_even_if_status_reset(engine):
    """The unique notification key protects even if someone puts the task back to Not Started."""
    run(engine)
    with Session(engine) as s, s.begin():
        set_task_status(s, "A", NOT_STARTED, "oops", actor="m", clock=FixedClock(NOW), settings=base_settings())
    rep = run(engine)
    assert rep.sent == [] and count(engine, Message) == 1


# --- allow-list ----------------------------------------------------------------


def test_not_allowlisted_is_skipped_logged_and_never_sent(engine, caplog):
    rep = run(engine)
    assert dict(rep.skipped)["C"].startswith("recipient not in ALLOWLIST_EMAILS")
    n = notif(engine, "C")
    assert n.state == "skipped" and "ALLOWLIST" in n.reason
    assert count(engine, Message, Message.to_addr == OUTSIDER) == 0
    with Session(engine) as s:
        assert s.get(Task, "C").status == NOT_STARTED
    assert len(events(engine, "notification_skipped")) == 1
    assert any("skipped" in r.getMessage() for r in caplog.records)
    run(engine)
    assert len(events(engine, "notification_skipped")) == 1  # logged once, not every loop


def test_skipped_upgrades_when_allowlisted(engine):
    run(engine)
    rep = run(engine, base_settings().model_copy(update={"allowlist_emails": [T1, T2, OUTSIDER]}))
    assert rep.sent == ["C"]
    n = notif(engine, "C")
    assert n.state == "sent" and count(engine, Notification, Notification.task_id == "C") == 1


# --- pause -----------------------------------------------------------------------


def test_paused_sends_nothing(engine):
    with Session(engine) as s, s.begin():
        set_paused(s, True, actor="m", reason="drill", sim_utc=datetime(2026, 12, 5))
    rep = run(engine)
    assert rep.paused and rep.sent == [] and rep.skipped == []
    assert count(engine, Message) == 0 and count(engine, Notification) == 0
    with Session(engine) as s:
        assert s.get(Task, "A").status == NOT_STARTED


# --- dry run with a real provider ---------------------------------------------------


def test_dry_run_real_provider_records_once_and_sends_nothing(engine):
    fake = FakeRealProvider()
    for _ in range(3):
        rep = run(engine, base_settings(dry_run=True), provider=fake, clock=OffsetClock(NOW))
    assert fake.sent == []
    assert count(engine, Message) == 1  # one stored copy per key, not one per loop
    with Session(engine) as s:
        m = s.scalars(select(Message)).one()
        assert m.dry_run and m.provider == "fake" and m.task_id == "A"
        assert s.get(Task, "A").status == NOT_STARTED  # nobody was told
    assert notif(engine, "A").state == "dry_run"
    assert len(events(engine, "notification_dry_run")) == 1
    assert rep.dry_run == []  # third run: nothing new


def test_dry_run_then_live_upgrades_same_row(engine):
    fake = FakeRealProvider()
    run(engine, base_settings(dry_run=True), provider=fake, clock=OffsetClock(NOW))
    rep = run(engine, base_settings(dry_run=False), provider=fake, clock=OffsetClock(NOW))
    assert rep.sent == ["A"] and len(fake.sent) == 1
    assert fake.sent[0].headers["Auto-Submitted"] == "auto-generated"
    assert notif(engine, "A").state == "sent" and notif(engine, "A").message_id == "<fake-1@test>"
    assert count(engine, Notification, Notification.task_id == "A") == 1


def test_mock_ignores_dry_run(engine):
    """Approved: the mock never delivers, so it 'sends' into the messages table even with DRY_RUN=true."""
    rep = run(engine, base_settings(dry_run=True))
    assert rep.sent == ["A"]


# --- guard for real providers ----------------------------------------------------


def test_real_provider_refused_with_clock_offset(engine):
    fake = FakeRealProvider()
    rep = run(engine, base_settings(dry_run=False), provider=fake, clock=OffsetClock(NOW, timedelta(hours=1)))
    assert fake.sent == [] and "clock" in dict(rep.skipped)["A"]
    assert notif(engine, "A").state == "skipped"


def test_mock_ignores_clock_offset(engine):
    rep = run(engine, clock=OffsetClock(NOW, timedelta(hours=1)))
    assert rep.sent == ["A"]


def test_hourly_cap_auto_pauses(engine, tmp_path):
    settings = base_settings(dry_run=False, max_outbound_per_hour=1)
    settings = settings.model_copy(update={"allowlist_emails": [T1, T2, OUTSIDER]})
    fake = FakeRealProvider()
    rep = run(engine, settings, provider=fake, clock=OffsetClock(NOW))
    assert len(fake.sent) == 1 and rep.auto_paused
    with Session(engine) as s:
        assert is_paused(s)
    ev = events(engine, "pause_on")
    assert ev and ev[0].actor == "agent" and "MAX_OUTBOUND_PER_HOUR" in ev[0].reason


# --- crash / failure / resend --------------------------------------------------------


def test_crash_mid_send_leaves_reserved_and_never_resends(engine):
    with pytest.raises(SystemExit):
        run(engine, provider=CrashingProvider(engine, FixedClock(NOW)))
    assert notif(engine, "A").state == "reserved"
    rep = run(engine)  # agent restarted
    assert rep.sent == [] and "A" in rep.flagged_reserved
    assert count(engine, Message) == 0
    assert notif(engine, "A").state == "reserved"


def test_provider_error_marks_failed_without_retry(engine):
    rep = run(engine, provider=FailingProvider(engine, FixedClock(NOW)))
    assert "A" in rep.failed
    n = notif(engine, "A")
    assert n.state == "failed" and "SMTP down" in n.reason
    assert run(engine).sent == []
    with Session(engine) as s:
        assert s.get(Task, "A").status == NOT_STARTED
    assert len(events(engine, "notification_failed")) == 1


def test_resend_reserved_row(engine):
    with pytest.raises(SystemExit):
        run(engine, provider=CrashingProvider(engine, FixedClock(NOW)))
    n_id = notif(engine, "A").id
    clock = FixedClock(NOW)
    mid = resend_notification(engine, MockMailProvider(engine, clock), base_settings(), clock, n_id,
                              actor="manager", reason="assignee confirmed no email arrived")
    n = notif(engine, "A")
    assert n.state == "sent" and n.message_id == mid
    assert count(engine, Message) == 1
    ev = events(engine, "notification_resend")
    assert ev[0].actor == "manager" and ev[0].reason == "assignee confirmed no email arrived"
    with Session(engine) as s:
        assert s.get(Task, "A").status == READY_NOTIFIED


def test_resend_rules(engine):
    run(engine)
    clock = FixedClock(NOW)
    mp = MockMailProvider(engine, clock)
    with pytest.raises(ValueError):  # already sent
        resend_notification(engine, mp, base_settings(), clock, notif(engine, "A").id, actor="m", reason="x")
    with pytest.raises(ValueError):  # skipped rows are not resendable (fix the allow-list instead)
        resend_notification(engine, mp, base_settings(), clock, notif(engine, "C").id, actor="m", reason="x")
    with pytest.raises(KeyError):
        resend_notification(engine, mp, base_settings(), clock, 9999, actor="m", reason="x")


def test_resend_requires_reason_and_respects_pause(engine):
    run(engine, provider=FailingProvider(engine, FixedClock(NOW)))
    clock = FixedClock(NOW)
    mp = MockMailProvider(engine, clock)
    n_id = notif(engine, "A").id
    with pytest.raises(ValueError):
        resend_notification(engine, mp, base_settings(), clock, n_id, actor="m", reason=" ")
    with Session(engine) as s, s.begin():
        set_paused(s, True, actor="m", reason="drill", sim_utc=datetime(2026, 12, 5))
    with pytest.raises(ValueError, match="paused"):
        resend_notification(engine, mp, base_settings(), clock, n_id, actor="m", reason="retry")
    assert notif(engine, "A").state == "failed"


def test_resend_real_provider_goes_through_guard(engine):
    run(engine, provider=FailingProvider(engine, FixedClock(NOW)))
    fake = FakeRealProvider()
    with pytest.raises(ValueError, match="clock"):
        resend_notification(engine, fake, base_settings(dry_run=False), OffsetClock(NOW, timedelta(minutes=5)),
                            notif(engine, "A").id, actor="m", reason="retry")
    assert fake.sent == []


# --- agent loop -------------------------------------------------------------------


def test_agent_tick_notifies(engine):
    from cutover.agent.main import tick

    clock = FixedClock(NOW)
    tick(engine, clock, base_settings(), loop_count=1, mailer=MockMailProvider(engine, clock))
    tick(engine, clock, base_settings(), loop_count=2, mailer=MockMailProvider(engine, clock))
    assert count(engine, Message) == 1 and notif(engine, "A").state == "sent"


def test_provider_factory():
    from cutover.adapters.mail_factory import make_mail_provider

    assert make_mail_provider(base_settings(), None, FixedClock(NOW)).name == "mock"
    with pytest.raises(ValueError, match="not supported"):
        make_mail_provider(base_settings(mail_provider="smtp"), None, FixedClock(NOW))


# --- manual run + race with the agent loop ------------------------------------------


def test_run_now_records_who_triggered_it(engine):
    from cutover.engine.notifier import run_now

    clock = FixedClock(NOW)
    rep = run_now(engine, MockMailProvider(engine, clock), base_settings(), clock, actor="manager")
    assert rep.sent == ["A"]
    ev = events(engine, "notifier_run_manual")
    assert len(ev) == 1 and ev[0].actor == "manager"
    assert json.loads(ev[0].after_json)["sent"] == ["A"]
    rep2 = run_now(engine, MockMailProvider(engine, clock), base_settings(), clock, actor="manager")
    assert rep2.sent == [] and count(engine, Message) == 1  # still idempotent


def test_run_now_when_paused(engine):
    from cutover.engine.notifier import run_now

    with Session(engine) as s, s.begin():
        set_paused(s, True, actor="m", reason="drill", sim_utc=datetime(2026, 12, 5))
    clock = FixedClock(NOW)
    rep = run_now(engine, MockMailProvider(engine, clock), base_settings(), clock, actor="manager")
    assert rep.paused and count(engine, Message) == 0
    assert len(events(engine, "notifier_run_manual")) == 1


def test_race_with_other_process_never_double_sends(engine, monkeypatch):
    """Agent loop and the UI button run at the same moment: both see 'no notification
    yet'; the second insert hits the unique key and must back off without sending."""
    import cutover.engine.notifier as notifier

    original = notifier._reserve

    def other_process_wins(s, n, key, provider):
        with Session(engine) as other, other.begin():
            other.add(Notification(task_id=key.task_id, kind="ready", recipient=key.recipient, sequence=1,
                                   state="sent", provider="mock", created_utc=NOW.replace(tzinfo=None),
                                   updated_utc=NOW.replace(tzinfo=None)))
        return original(s, n, key, provider)

    monkeypatch.setattr(notifier, "_reserve", other_process_wins)
    rep = run(engine)
    assert rep.sent == [] and count(engine, Message) == 0
    assert count(engine, Notification, Notification.task_id == "A") == 1


@pytest.mark.parametrize(("prefix", "expected"), [
    ("[PoC] ", "[PoC] [CUT:A] Action required: Open client"),
    ("[PoC]", "[PoC] [CUT:A] Action required: Open client"),  # docker compose strips trailing spaces
    ("", "[CUT:A] Action required: Open client"),
])
def test_subject_prefix_spacing(engine, prefix, expected):
    run(engine, base_settings(email_subject_prefix=prefix))
    with Session(engine) as s:
        assert s.scalars(select(Message)).one().subject == expected


# --- template: greeting and planned-start wording ------------------------------------


def _task(start=None):
    return Task(task_id="X", name="Do it", system="S4", phase="Tech", stream="Basis", primary_email=T1,
                assigned_to="Some Name", planned_start_utc=start, planned_end_utc=None, status=NOT_STARTED)


def test_greeting_uses_people_name():
    from cutover.engine.notifier import render_ready_email

    body = render_ready_email(_task(), [], base_settings(), recipient_name="Asha Rao").body
    assert body.startswith("Hello Asha Rao,")


def test_greeting_falls_back_to_email_address():
    from cutover.engine.notifier import render_ready_email

    for name in (None, "", "   "):
        body = render_ready_email(_task(), [], base_settings(), recipient_name=name).body
        assert body.startswith(f"Hello {T1},")


def test_wording_with_planned_start():
    from cutover.engine.notifier import render_ready_email

    body = render_ready_email(_task(datetime(2026, 12, 5, 2, 30)), [], base_settings(), recipient_name=None).body
    assert "its planned start has been reached" in body
    assert "no planned start time" not in body


def test_wording_without_planned_start():
    from cutover.engine.notifier import render_ready_email

    body = render_ready_email(_task(None), [], base_settings(), recipient_name=None).body
    assert "it has no planned start time" in body
    assert "planned start has been reached" not in body


def test_notifier_greets_from_people_sheet(tmp_path):
    path = write_plan(tmp_path / "p.xlsx", [row("A", "Open client", T1), row("B", "Other", T2)],
                      people=[{"email": "Tester1@example.com", "name": "Asha Rao"}])
    eng = make_engine(f"sqlite:///{tmp_path / 'db2.sqlite'}")
    init_db(eng)
    run_import(eng, ExcelPlanSource(path), base_settings(), FixedClock(NOW), actor="test")
    run(eng)
    with Session(eng) as s:
        bodies = {m.task_id: m.body for m in s.scalars(select(Message))}
    assert bodies["A"].startswith("Hello Asha Rao,")
    assert bodies["B"].startswith(f"Hello {T2},")  # not in People -> email address
    assert "it has no planned start time" in bodies["A"]
    eng.dispose()


def test_notifier_wording_with_reached_start(engine):
    run(engine)  # task A in the fixture has a planned start of 2026-12-05 08:00 (before NOW)
    with Session(engine) as s:
        body = s.scalars(select(Message).where(Message.task_id == "A")).one().body
    assert "its planned start has been reached" in body and body.startswith(f"Hello {T1},")
