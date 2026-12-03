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
