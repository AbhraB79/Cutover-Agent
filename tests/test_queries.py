"""Shared read-only queries (dashboard + chatbot) and the read-only connection."""

from datetime import datetime

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from chat_helpers import NOW, T1, T3, build, settings
from cutover.adapters.mail_mock import MockMailProvider
from cutover.engine.access import make_principal
from cutover.engine.followups import process_followups
from cutover.engine.queries import completion_curve, kpis, ladder_counts, progress_by, snapshot
from cutover.engine.task_repo import override_status


@pytest.fixture
def env(tmp_path):
    engine, ro, clock, plan = build(tmp_path)
    yield engine, ro, clock, plan
    engine.dispose()
    ro.dispose()


def snap(ro, now=NOW, **who):
    with Session(ro) as s:
        return snapshot(s, make_principal(s, **who), now, settings())


def test_readonly_engine_cannot_write(env):
    _, ro, _, _ = env
    with ro.begin() as c, pytest.raises(sa.exc.OperationalError):
        c.execute(sa.text("UPDATE tasks SET status = 'Completed'"))
    with ro.begin() as c, pytest.raises(sa.exc.OperationalError):
        c.execute(sa.text("INSERT INTO app_state (key, value, updated_utc) VALUES ('paused', 'true', '2026-01-01')"))


def test_snapshot_groups_overdue_and_scope(env):
    _, ro, _, _ = env
    sn = snap(ro, role="Leadership")
    by = sn.by_id()
    assert [r.task_id for r in sn.rows] == ["A", "B", "C", "D", "E"]
    assert by["A"].group == "ready" and by["B"].group == "waiting"
    assert by["A"].overdue and by["A"].minutes_late == 120 and by["A"].critical
    assert by["B"].overdue and by["B"].group == "waiting"  # planned end passed while it still waits on A
    assert {r.task_id for r in snap(ro, role="Assignee", email=T1).rows} == {"A", "C"}


def test_predecessors_outside_scope_are_hidden(env):
    _, ro, _, _ = env
    b = snap(ro, role="Workstream Lead", stream="Finance").by_id()["B"]
    assert [(x.task_id, x.status) for x in b.blockers] == [(None, None)]  # Phase 9: not even the status of a hidden task
    b_all = snap(ro, role="Leadership").by_id()["B"]
    assert [x.task_id for x in b_all.blockers] == ["A"]


def test_status_reason_and_ladder_stage(env):
    engine, ro, clock, plan = env
    clock.dt = datetime(2026, 12, 5, 10, 20, tzinfo=NOW.tzinfo)
    process_followups(engine, MockMailProvider(engine, clock), settings(), clock)
    override_status(engine, plan, "C", "On Hold - Manager", "waiting for bank confirmation", actor="m", clock=clock)
    by = snap(ro, now=clock.dt, role="Leadership").by_id()
    assert by["A"].ladder_stage == "reminder 1" and by["A"].next_followup == "reminder 2"
    assert by["C"].group == "on_hold" and by["C"].status_reason == "waiting for bank confirmation"
    assert by["C"].ladder_stage is None or by["C"].next_followup is None
    counts = ladder_counts(list(by.values()))
    assert counts["reminder 1"] >= 1 and set(counts) >= {"not started", "finished"}


def test_aggregations(env):
    engine, ro, clock, plan = env
    override_status(engine, plan, "A", "Completed", "done", actor="m", clock=clock)
    rows = snap(ro, role="Leadership").rows
    k = kpis(rows)
    assert (k["total"], k["completed"], k["pct_complete"]) == (5, 1, 20.0)
    assert k["overdue"] == 4  # B, C, D, E (A is completed)
    # FR-11: none is flagged critical in the plan, but all four are still open at 12:00 and
    # finish together at the forecast end (12:00 + 2h), so all four drive the cutover end.
    assert k["critical_overdue"] == 4 and all(r.on_critical_path for r in rows if r.task_id != "A")
    phases = progress_by(rows, "phase")
    assert [p["phase"] for p in phases] == ["Tech Cutover", "Data Load"]
    assert phases[0]["completed"] == 1 and phases[0]["pct_complete"] == 100.0
    streams = {p["stream"]: p for p in progress_by(rows, "stream")}
    assert streams["Finance"]["total"] == 3
    curve = completion_curve(rows)
    assert len(curve["actual"]) == 1 and curve["planned"][-1][1] == len(curve["planned"])
    with pytest.raises(ValueError):
        progress_by(rows, "owner")


def test_assignee_scope_in_aggregations(env):
    _, ro, _, _ = env
    rows = snap(ro, role="Assignee", email=T3).rows
    assert kpis(rows)["total"] == 3


# --- Readiness "All tasks" table and the audit log (UI fixes) ----------------------------------

from cutover.db import Message as _Message  # noqa: E402
from cutover.db import record_event  # noqa: E402
from cutover.engine.access import AccessError  # noqa: E402
from cutover.engine.queries import AUDIT_LIMITS, audit_log, last_notifications, task_table  # noqa: E402
from chat_helpers import IST  # noqa: E402
from datetime import UTC  # noqa: E402


def test_last_notifications_newest_per_task_and_dry_run(env):
    engine, ro, _, _ = env
    with Session(engine) as s, s.begin():
        s.add(_Message(direction="out", provider="imap_smtp", message_id="<later@x>", from_addr="a", to_addr=T1,
                       subject="s", body="b", task_id="A", dry_run=True, real_utc=datetime(2026, 12, 5, 7),
                       sim_utc=datetime(2026, 12, 5, 6, 0)))
    with Session(ro) as s:
        last = last_notifications(s, ["A", "C", "B"])
        assert last["A"] == (datetime(2026, 12, 5, 6, 0, tzinfo=UTC), True)
        assert last["C"][1] is False and "B" not in last  # B was never emailed
        assert last_notifications(s, ["C"]).keys() == {"C"} and last_notifications(s, []) == {}


def test_task_table_columns_and_filters(env):
    _, ro, _, _ = env
    sn = snap(ro, role="Leadership")
    with Session(ro) as s:
        last = last_notifications(s, [r.task_id for r in sn.rows])
    rows = task_table(sn.rows, last, IST)
    assert list(rows[0]) == ["Task ID", "Name", "Stream", "Assignee", "Status", "Planned start", "Planned end",
                             "Last notification", "Next follow-up"]
    by_id = {r["Task ID"]: r for r in rows}
    assert by_id["A"]["Status"] == "Ready - Notified" and by_id["A"]["Last notification"].startswith("2026-12-05")
    assert by_id["B"]["Last notification"] == "-" and by_id["A"]["Planned start"] == "2026-12-05 08:00"
    assert {r["Task ID"] for r in task_table(sn.rows, last, IST, statuses=["Not Started"])} == {"B"}
    assert {r["Task ID"] for r in task_table(sn.rows, last, IST, streams=["Finance"])} == {"B", "C", "D"}
    assert task_table(sn.rows, last, IST, statuses=["Completed"]) == []


def _audit(ro, role="Cutover Manager", **kw):
    with Session(ro) as s:
        return audit_log(s, make_principal(s, role=role), IST, **kw)


SECRET = "sk-ant-test-secret-value"


def test_audit_log_is_for_coordinators_only(env):
    _, ro, _, _ = env
    with Session(ro) as s:
        for who in ({"role": "Assignee", "email": T1}, {"role": "Workstream Lead", "stream": "Basis"}):
            with pytest.raises(AccessError):
                audit_log(s, make_principal(s, **who), IST)
    assert _audit(ro) and _audit(ro, role="Leadership")


def test_audit_log_newest_first_limit_task_filter_and_timezone(env):
    engine, ro, _, _ = env
    with Session(engine) as s, s.begin():
        record_event(s, actor="agent", event_type="reply_processed", sim_utc=datetime(2026, 12, 5, 6, 30),
                     entity_type="message", entity_id="<m1@x>", after={"task_id": "C", "decision": "HOLD"},
                     reason="reply is unclear")
    rows = _audit(ro)
    ids = [r.event_id for r in rows]
    assert ids == sorted(ids, reverse=True)
    assert rows[0].event_type == "reply_processed" and rows[0].task_id == "C"
    assert rows[0].sim_time == "2026-12-05 12:00:00"  # 06:30 UTC in Asia/Kolkata
    assert "decision=HOLD" in rows[0].detail and "reply is unclear" in rows[0].detail
    assert len(_audit(ro, limit=1)) == 1 and max(AUDIT_LIMITS) == 500
    only_c = _audit(ro, task_id="C")
    assert only_c and {r.task_id for r in only_c} == {"C"}
    assert any(r.event_type == "reply_processed" for r in only_c)  # matched through after.task_id
    assert all(r.task_id == "A" for r in _audit(ro, task_id="A"))


def test_audit_detail_never_shows_text_addresses_or_secrets(env, monkeypatch):
    engine, ro, _, _ = env
    with Session(engine) as s, s.begin():
        record_event(s, actor="agent", event_type="plan_update_failed", sim_utc=datetime(2026, 12, 5, 6, 0),
                     entity_type="task", entity_id="A",
                     before={"status": "Ready - Notified"},
                     after={"status": "Completed", "comments": "SECRET COMMENT TEXT", "body": "EMAIL BODY TEXT",
                            "subject": "SUBJECT TEXT", "recipient": "victim@example.com"},
                     reason=f"sender asha.rao@example.com said {SECRET} " + "x" * 300)
    [row] = [r for r in _audit(ro, task_id="A", secrets=(SECRET,)) if r.event_type == "plan_update_failed"]
    assert "Ready - Notified -> Completed" in row.detail
    for leaked in ("SECRET COMMENT", "EMAIL BODY", "SUBJECT TEXT", "victim@", "asha.rao@", SECRET):
        assert leaked not in row.detail
    assert "as****@example.com" in row.detail and len(row.detail) <= 160
