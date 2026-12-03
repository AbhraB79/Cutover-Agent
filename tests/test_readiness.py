"""FR-02 readiness rules (pure functions, hand-built tasks, fixed 'now')."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from cutover.engine.readiness import (
    TaskView,
    blocking_predecessors,
    evaluate,
    is_overdue,
    is_ready,
    newly_ready_after,
)
from cutover.engine.status import BLOCKED, COMPLETED, IN_PROGRESS, NOT_STARTED, ON_HOLD_MANAGER

IST = ZoneInfo("Asia/Kolkata")
NOW = datetime(2026, 12, 5, 10, 0, tzinfo=IST)

_row = iter(range(2, 10_000))


def tv(task_id, preds=(), status=NOT_STARTED, email="a@example.com", start=None, end=None, **kw) -> TaskView:
    return TaskView(task_id=task_id, name=f"Task {task_id}", status=status, planned_start=start,
                    planned_end=end, primary_email=email, predecessors=tuple(preds),
                    sheet_row=next(_row), **kw)


def plan(*tasks: TaskView) -> dict[str, TaskView]:
    return {t.task_id: t for t in tasks}


def ids(items) -> list[str]:
    return [i.task_id for i in items]


def done(tasks, *task_ids, status=COMPLETED):
    """Copy of tasks with the given ids set to status (TaskView is immutable)."""
    from dataclasses import replace
    return {k: (replace(v, status=status) if k in task_ids else v) for k, v in tasks.items()}


# --- basics -------------------------------------------------------------------


def test_root_task_without_start_is_ready():
    r = evaluate(plan(tv("A")), NOW, paused=False)
    assert ids(r.ready) == ["A"] and r.unassigned_ready == [] and r.waiting == []


def test_ready_without_email_goes_to_unassigned_ready():
    r = evaluate(plan(tv("A", email=None)), NOW, paused=False)
    assert r.ready == [] and ids(r.unassigned_ready) == ["A"]
    assert not is_ready(tv("A", email=None), {}, NOW, paused=False)


# --- diamond ------------------------------------------------------------------


@pytest.fixture
def diamond():
    return plan(tv("A"), tv("B", ["A"]), tv("C", ["A"]), tv("D", ["B", "C"]))


def test_diamond_initial(diamond):
    r = evaluate(diamond, NOW, paused=False)
    assert ids(r.ready) == ["A"]
    w = {x.task_id: x for x in r.waiting}
    assert set(w) == {"B", "C", "D"}
    assert [b.task_id for b in w["D"].blockers] == ["B", "C"]


def test_diamond_one_branch_done_still_waits(diamond):
    t = done(diamond, "A", "B")
    r = evaluate(t, NOW, paused=False)
    assert ids(r.ready) == ["C"]
    d = next(x for x in r.waiting if x.task_id == "D")
    assert [(b.task_id, b.status) for b in d.blockers] == [("C", NOT_STARTED)]
    assert newly_ready_after("B", t, NOW, paused=False).ready == []


def test_diamond_both_branches_done_releases_d(diamond):
    t = done(diamond, "A", "B", "C")
    assert ids(evaluate(t, NOW, paused=False).ready) == ["D"]
    assert ids(newly_ready_after("C", t, NOW, paused=False).ready) == ["D"]


def test_completing_root_releases_both_branches(diamond):
    t = done(diamond, "A")
    assert ids(newly_ready_after("A", t, NOW, paused=False).ready) == ["B", "C"]


# --- planned start ------------------------------------------------------------


def test_future_start_waits_with_starts_at():
    start = NOW + timedelta(hours=2)
    r = evaluate(plan(tv("A", start=start)), NOW, paused=False)
    assert r.ready == [] and r.waiting[0].starts_at == start
    assert any("planned start" in x for x in r.waiting[0].reasons)


def test_start_exactly_now_is_ready():
    assert ids(evaluate(plan(tv("A", start=NOW)), NOW, paused=False).ready) == ["A"]


def test_past_start_is_ready():
    assert ids(evaluate(plan(tv("A", start=NOW - timedelta(days=1))), NOW, paused=False).ready) == ["A"]


def test_missing_start_is_ready_once_predecessors_done():
    t = plan(tv("A", status=COMPLETED), tv("B", ["A"], start=None))
    assert ids(evaluate(t, NOW, paused=False).ready) == ["B"]


def test_future_start_and_predecessor_both_reported():
    t = plan(tv("A"), tv("B", ["A"], start=NOW + timedelta(hours=1)))
    w = next(x for x in evaluate(t, NOW, paused=False).waiting if x.task_id == "B")
    assert len(w.reasons) == 2 and w.blockers[0].task_id == "A"


# --- predecessor states -------------------------------------------------------


@pytest.mark.parametrize("pred_status", [BLOCKED, ON_HOLD_MANAGER, IN_PROGRESS, NOT_STARTED, "Something odd"])
def test_successor_not_ready_unless_predecessor_completed(pred_status):
    t = plan(tv("A", status=pred_status), tv("B", ["A"]))
    r = evaluate(t, NOW, paused=False)
    assert "B" not in ids(r.ready) + ids(r.unassigned_ready)
    b = next(x for x in r.waiting if x.task_id == "B")
    assert [(x.task_id, x.status) for x in b.blockers] == [("A", pred_status)]
    assert blocking_predecessors(t["B"], t)[0].status == pred_status


def test_completed_status_is_case_insensitive():
    t = plan(tv("A", status=" completed "), tv("B", ["A"]))
    assert ids(evaluate(t, NOW, paused=False).ready) == ["B"]


def test_unknown_predecessor_blocks():
    t = plan(tv("B", ["GHOST"]))
    r = evaluate(t, NOW, paused=False)
    assert r.ready == [] and r.waiting[0].blockers[0].task_id == "GHOST"
    assert r.waiting[0].blockers[0].status is None


# --- task's own status --------------------------------------------------------


@pytest.mark.parametrize("own", [IN_PROGRESS, COMPLETED, BLOCKED, ON_HOLD_MANAGER])
def test_only_not_started_tasks_can_be_ready_or_waiting(own):
    r = evaluate(plan(tv("A", status=own)), NOW, paused=False)
    assert r.ready == r.unassigned_ready == r.waiting == r.held_by_pause == []


def test_not_started_case_insensitive():
    assert ids(evaluate(plan(tv("A", status="not started")), NOW, paused=False).ready) == ["A"]


# --- pause --------------------------------------------------------------------


def test_pause_holds_everything(diamond):
    t = done(plan(tv("X", email=None), *diamond.values()), "A", "B", "C")
    r = evaluate(t, NOW, paused=True)
    assert r.ready == [] and r.unassigned_ready == []
    assert ids(r.held_by_pause) == ["D", "X"]  # plan order (X created after the fixture)
    assert not is_ready(t["D"], t, NOW, paused=True)
    rel = newly_ready_after("C", t, NOW, paused=True)
    assert rel.ready == [] and rel.unassigned_ready == []


# --- quarantine / removed -----------------------------------------------------


def test_quarantined_never_ready():
    t = plan(tv("A", quarantined=True, quarantine_reason="dependency cycle (A)"))
    r = evaluate(t, NOW, paused=False)
    assert r.ready == [] and r.unassigned_ready == []
    assert "dependency cycle" in " ".join(r.waiting[0].reasons)


def test_removed_tasks_ignored():
    r = evaluate(plan(tv("A", removed=True)), NOW, paused=False)
    assert r.ready == r.waiting == r.overdue == []


# --- many predecessors (like TS-LEG-024) --------------------------------------


def test_four_predecessors():
    preds = ["P1", "P2", "P3", "P4"]
    t = plan(*(tv(p) for p in preds), tv("X", preds))
    t3 = done(t, "P1", "P2", "P3")
    x = next(w for w in evaluate(t3, NOW, paused=False).waiting if w.task_id == "X")
    assert [b.task_id for b in x.blockers] == ["P4"]
    t4 = done(t, *preds)
    assert ids(evaluate(t4, NOW, paused=False).ready) == ["X"]
    assert ids(newly_ready_after("P4", t4, NOW, paused=False).ready) == ["X"]


# --- overdue ------------------------------------------------------------------


def test_is_overdue():
    end = NOW
    assert not is_overdue(tv("A", end=end), NOW)  # equal is not late
    assert is_overdue(tv("A", end=end), NOW + timedelta(seconds=1))
    assert not is_overdue(tv("A", end=end), NOW - timedelta(minutes=1))
    assert not is_overdue(tv("A", end=end, status=COMPLETED), NOW + timedelta(days=1))
    assert is_overdue(tv("A", end=end, status=BLOCKED), NOW + timedelta(days=1))
    assert not is_overdue(tv("A", end=None), NOW)
    assert not is_overdue(tv("A", end=end, removed=True), NOW + timedelta(days=1))


def test_overdue_list_independent_of_readiness():
    t = plan(tv("A", end=NOW - timedelta(minutes=30), status=IN_PROGRESS),
             tv("B", ["A"], end=NOW - timedelta(minutes=5)), tv("C", end=NOW + timedelta(hours=1)))
    r = evaluate(t, NOW, paused=False)
    assert ids(r.overdue) == ["A", "B"]
    assert r.overdue[0].minutes_late == 30
