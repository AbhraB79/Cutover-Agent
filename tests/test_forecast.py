"""FR-11 schedule forecast: the pure CPM forecast (engine.forecast), incl. time travel."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from cutover.engine.forecast import ForecastInput, forecast
from cutover.engine.status import BLOCKED, COMPLETED, IN_PROGRESS, ON_HOLD_MANAGER, READY_NOTIFIED

IST = ZoneInfo("Asia/Kolkata")


def at(h, m=0, day=5):
    return datetime(2026, 12, day, h, m, tzinfo=IST)


def t(tid, preds=(), dur=60, row=0, **kw) -> ForecastInput:
    return ForecastInput(task_id=tid, name=tid, predecessors=tuple(preds), duration_min=dur, sheet_row=row, **kw)


START = at(8)


def chain():
    """A(60) -> B(120) -> D(30);  A -> C(30) -> D.  Critical: A, B, D. Planned end 11:30."""
    return [t("A", row=1), t("B", ["A"], 120, row=2), t("C", ["A"], 30, row=3), t("D", ["B", "C"], 30, row=4)]


def run(tasks, now, **kw):
    kw.setdefault("cutover_start", START)
    return forecast(tasks, now, **kw)


def test_baseline_derived_from_cutover_start_and_on_time_before_start():
    fc = run(chain(), at(7))
    assert fc.planned_end == at(11, 30) and fc.forecast_end == at(11, 30) and fc.slip_min == 0
    a = fc.tasks["A"]
    assert (a.baseline_start, a.baseline_end, a.baseline_derived) == (at(8), at(9), True)
    assert fc.tasks["D"].baseline_start == at(11)  # waits for the longer branch B (09:00 + 2h)
    assert fc.critical_path == ("A", "B", "D")
    assert {tid for tid, f in fc.tasks.items() if f.on_critical_path} == {"A", "B", "D"}
    assert not fc.tasks["C"].critical and not fc.partial and not fc.lower_bound


def test_plan_dates_win_over_derived():
    tasks = [t("A", planned_start=at(9), planned_end=at(9, 45), row=1), t("B", ["A"], 30, row=2)]
    fc = run(tasks, at(7))
    a, b = fc.tasks["A"], fc.tasks["B"]
    assert (a.baseline_start, a.baseline_end, a.baseline_derived) == (at(9), at(9, 45), False)
    assert (b.baseline_start, b.baseline_end, b.baseline_derived) == (at(9, 45), at(10, 15), True)


def test_dates_without_duration_use_plan_span():
    fc = run([t("A", dur=None, planned_start=at(9), planned_end=at(10))], at(7), cutover_start=None)
    assert fc.tasks["A"].cannot_forecast is None and fc.forecast_end == at(10)


def test_time_travel_not_started_root_slips_with_now():
    """Nobody starts A: every hour of time travel moves the whole cutover by an hour."""
    tasks = chain()
    assert run(tasks, at(8)).slip_min == 0
    fc = run(tasks, at(9))
    assert fc.slip_min == 60 and fc.forecast_end == at(12, 30)
    assert fc.tasks["A"].overdue is False and fc.tasks["A"].slip_min == 60
    fc = run(tasks, at(8, day=6))  # +1 day
    assert fc.slip_min == 24 * 60
    assert set(fc.at_risk) == {"A", "B", "C", "D"}


def test_completed_early_pulls_successors_in():
    tasks = [t("A", status=COMPLETED, actual_start=at(8), actual_end=at(8, 30), row=1), t("B", ["A"], 60, row=2)]
    fc = run(tasks, at(8, 30))
    assert fc.tasks["B"].forecast_end == at(9, 30) and fc.slip_min == -30


def test_completed_late_pushes_successors():
    tasks = [t("A", status=COMPLETED, actual_end=at(9, 40), row=1), t("B", ["A"], 60, row=2)]
    fc = run(tasks, at(9, 40))
    assert fc.tasks["A"].slip_min == 40 and fc.tasks["B"].forecast_end == at(10, 40) and fc.slip_min == 40


def test_completed_without_actual_end_is_noted_not_guessed_later():
    fc = run([t("A", status=COMPLETED, row=1)], at(12))
    a = fc.tasks["A"]
    assert a.forecast_end == at(9) and "actual end" in a.note


def test_in_progress_on_track_and_overrun_clamped_by_min_remaining():
    tasks = [t("A", status=IN_PROGRESS, actual_start=at(8), row=1), t("B", ["A"], 60, row=2)]
    assert run(tasks, at(8, 30)).tasks["A"].forecast_end == at(9)
    fc = run(tasks, at(8, 50))  # 10 min left but at least 15 more assumed
    assert fc.tasks["A"].forecast_end == at(9, 5)
    fc = run(tasks, at(10))  # planned 09:00, still running
    a = fc.tasks["A"]
    assert a.forecast_end == at(10, 15) and a.slip_min == 75 and a.overdue and "longer" in a.note
    assert fc.tasks["B"].forecast_end == at(11, 15) and fc.slip_min == 75
    assert run(tasks, at(10), min_remaining_min=0).tasks["A"].forecast_end == at(10)


def test_in_progress_without_actual_start_is_a_lower_bound():
    fc = run([t("A", status=IN_PROGRESS, row=1), t("B", ["A"], 60, row=2)], at(8, 30))
    assert fc.tasks["A"].lower_bound and fc.tasks["B"].lower_bound and fc.lower_bound
    assert fc.tasks["A"].forecast_end == at(9)


def test_blocked_adds_no_delay_before_planned_end_then_every_minute_after():
    tasks = [t("A", status=BLOCKED, row=1), t("B", ["A"], 60, row=2)]
    fc = run(tasks, at(8, 30))
    assert fc.tasks["A"].forecast_end == at(9) and fc.slip_min == 0 and fc.lower_bound
    fc = run(tasks, at(9, 30))  # 30 min past A's planned end: 30 + 15 remaining
    assert fc.tasks["A"].slip_min == 45 and fc.slip_min == 45
    fc = run(tasks, at(10, 30))
    assert fc.slip_min == 105 and "A" in fc.at_risk and fc.tasks["A"].overdue


def test_on_hold_treated_like_blocked():
    fc = run([t("A", status=ON_HOLD_MANAGER, row=1)], at(10))
    assert fc.tasks["A"].forecast_end == at(10, 15) and fc.tasks["A"].lower_bound


def test_ready_notified_counts_as_not_started():
    fc = run([t("A", status=READY_NOTIFIED, row=1)], at(8, 30))
    assert fc.tasks["A"].forecast_end == at(9, 30)


def test_critical_path_switches_when_short_branch_slips():
    tasks = [t("A", status=COMPLETED, actual_end=at(9), row=1), t("B", ["A"], 120, status=IN_PROGRESS,
             actual_start=at(9), row=2), t("C", ["A"], 30, status=BLOCKED, row=3), t("D", ["B", "C"], 30, row=4)]
    fc = run(tasks, at(9, 30))
    assert fc.critical_path == ("B", "D")  # started tasks end the walk back
    fc = run(tasks, at(11, 30))  # C blocked 1h past its 09:30 planned end, B overran
    assert fc.tasks["C"].forecast_end == at(11, 45) and fc.tasks["B"].forecast_end == at(11, 45)
    assert {"B", "C", "D"} <= {tid for tid, f in fc.tasks.items() if f.on_critical_path}


def test_critical_flag_and_overdue_make_task_at_risk_below_threshold():
    tasks = [t("A", status=IN_PROGRESS, actual_start=at(8), critical_flag=True, row=1),
             t("X", dur=600, row=2)]  # X keeps A off the driving path
    fc = run(tasks, at(9, 5), min_remaining_min=0)
    a = fc.tasks["A"]
    assert not a.on_critical_path and a.critical and a.overdue and a.slip_min == 5 and a.at_risk


def test_slip_threshold_marks_at_risk():
    tasks = [t("A", row=1)]
    assert run(tasks, at(8, 29), slip_threshold_min=30).at_risk == ()
    assert run(tasks, at(8, 30), slip_threshold_min=30).at_risk == ("A",)


def test_cannot_forecast_without_anchor_propagates_downstream():
    fc = forecast(chain(), at(8))
    assert not fc.available and fc.partial
    reasons = dict(fc.cannot_forecast)
    assert "CUTOVER_START" in reasons["A"] and "upstream" in reasons["D"]
    assert [tid for tid, _ in fc.cannot_forecast] == ["A", "B", "C", "D"]


def test_missing_duration_quarantine_unknown_pred_status_and_cycle():
    tasks = [t("A", dur=None, row=1), t("B", ["A"], row=2), t("Q", quarantined=True, quarantine_reason="cycle",
             row=3), t("U", ["ZZZ"], row=4), t("S", status="Weird", row=5), t("C1", ["C2"], row=6),
             t("C2", ["C1"], row=7), t("OK", row=8)]
    fc = run(tasks, at(8))
    reasons = dict(fc.cannot_forecast)
    assert reasons["A"] == "no duration in the plan"
    assert reasons["B"] == "upstream cannot be forecast (A)"
    assert reasons["Q"].startswith("quarantined") and "ZZZ" in reasons["U"] and "Weird" in reasons["S"]
    assert reasons["C1"] == reasons["C2"] == "dependency cycle"
    assert fc.available and fc.partial and fc.forecast_end == at(9)  # OK still forecast


def test_explicit_root_start_does_not_need_cutover_start():
    fc = forecast([t("A", planned_start=at(10)), t("B", ["A"], row=1)], at(8))
    assert fc.available and fc.forecast_end == at(12)
