"""Phase 12 import rules for summary tasks (Parent Task ID / Completion Mode columns)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from cutover.adapters.plan_excel import ExcelPlanSource, make_plan_source
from cutover.config import Settings
from cutover.engine.plan_import import AUTO, MANUAL, build_plan, parse_completion_mode

import pytest

from plan_helpers import BASE_HEADERS, NEW_HEADERS, SUMMARY_HEADERS, auto_parent_plan, summary_task, write_plan

TZ = ZoneInfo("Asia/Kolkata")


def _build(tmp_path: Path, rows: list[dict], *, headers=SUMMARY_HEADERS, strict: bool = False, source=None):  # noqa: ANN001
    path = write_plan(tmp_path / "p.xlsx", rows, headers=headers)
    return build_plan((source or ExcelPlanSource)(path).load_tasks(), tz=TZ, day_hours=24, strict=strict)


def res_warn(rows: list[dict], tmp_path: Path) -> list:
    return _build(tmp_path, rows).report.warnings


def _codes(items) -> list[str]:  # noqa: ANN001
    return [i.code for i in items]


@pytest.mark.parametrize("value,mode", [(None, MANUAL), ("", MANUAL), ("auto", AUTO), (" AUTO ", AUTO),
                                        ("Manual", MANUAL)])
def test_parse_completion_mode(value, mode) -> None:  # noqa: ANN001
    assert parse_completion_mode(value) == mode


def test_unclear_completion_mode_is_refused_not_guessed() -> None:
    with pytest.raises(ValueError):
        parse_completion_mode("yes")


def test_auto_parent_with_19_children(tmp_path: Path) -> None:
    res = _build(tmp_path, auto_parent_plan(19))
    by = {t.task_id: t for t in res.tasks}
    assert res.report.errors == []
    assert by["P"].completion_mode == AUTO and by["P"].duration_minutes is None
    assert sum(t.parent_id == "P" for t in res.tasks) == 19
    # only C01 is dated: the import derives nothing it cannot be sure of (the forecast derives the span)
    assert by["P"].planned_start is None and by["P"].planned_end is None
    assert ("S", "P") in res.deps  # the successor still waits on the summary


def test_dates_derived_bottom_up_for_nested_summary(tmp_path: Path) -> None:
    rows = [summary_task("OUT", mode="Auto", duration=None), summary_task("IN", parent="OUT", mode="Auto",
                                                                         duration=None),
            summary_task("A", parent="IN", start="2026-01-10 06:00", duration="1h"),
            summary_task("B", parent="IN", start="2026-01-10 08:00", duration="2h"),
            summary_task("C", parent="OUT", start="2026-01-10 05:00", duration="30m")]
    by = {t.task_id: t for t in _build(tmp_path, rows).tasks}
    assert "missing_planned_start" not in [w.code for w in res_warn(rows, tmp_path) if w.task_id == "IN"]
    assert by["IN"].planned_start == datetime(2026, 1, 10, 6, 0, tzinfo=TZ)
    assert by["IN"].planned_end == datetime(2026, 1, 10, 10, 0, tzinfo=TZ)
    assert by["OUT"].planned_start == datetime(2026, 1, 10, 5, 0, tzinfo=TZ)
    assert by["OUT"].planned_end == datetime(2026, 1, 10, 10, 0, tzinfo=TZ)


def test_auto_without_children_warns(tmp_path: Path) -> None:
    res = _build(tmp_path, [summary_task("A", mode="Auto")])
    assert "auto_without_children" in _codes(res.report.warnings)
    assert res.tasks[0].duration_minutes == 60  # handled as an ordinary task: duration kept


def test_manual_parent_is_info_warning(tmp_path: Path) -> None:
    res = _build(tmp_path, [summary_task("P"), summary_task("C", parent="P")])
    assert "summary_manual" in _codes(res.report.warnings)
    assert res.report.errors == [] and {t.task_id: t.duration_minutes for t in res.tasks}["P"] == 60


def test_auto_summary_predecessors_and_duration_warned(tmp_path: Path) -> None:
    rows = [summary_task("X"), summary_task("P", mode="Auto", preds="X", start="2026-01-10 06:00", duration="5h"),
            summary_task("C", parent="P", start="2026-01-10 07:00")]
    res = _build(tmp_path, rows)
    codes = _codes(res.report.warnings)
    assert "summary_predecessors_not_inherited" in codes and "summary_duration_ignored" in codes
    p = {t.task_id: t for t in res.tasks}["P"]
    assert p.duration_minutes is None
    assert p.planned_end == datetime(2026, 1, 10, 8, 0, tzinfo=TZ)  # from the child, not start + 5h


def test_unknown_parent_quarantines_child_and_dependents(tmp_path: Path) -> None:
    res = _build(tmp_path, [summary_task("C", parent="NOPE"), summary_task("D", preds="C")])
    assert "unknown_parent" in _codes(res.report.errors)
    assert set(res.report.quarantined) == {"C", "D"}
    assert {t.task_id: t.parent_id for t in res.tasks}["C"] is None


def test_self_parent_and_parent_cycle_are_errors(tmp_path: Path) -> None:
    rows = [summary_task("S", parent="s"), summary_task("A", parent="B", mode="Auto"),
            summary_task("B", parent="A", mode="Auto"), summary_task("OK")]
    res = _build(tmp_path, rows)
    assert {"parent_self", "parent_cycle"} <= set(_codes(res.report.errors))
    assert set(res.report.quarantined) == {"S", "A", "B"}
    assert all(t.parent_id is None for t in res.tasks)


def test_parent_case_mismatch_resolves_with_warning(tmp_path: Path) -> None:
    res = _build(tmp_path, [summary_task("Parent-1", mode="Auto", duration=None),
                            summary_task("C", parent="parent-1")])
    assert {t.task_id: t.parent_id for t in res.tasks}["C"] == "Parent-1"
    assert "parent_case_mismatch" in _codes(res.report.warnings)


def test_bad_completion_mode_warns_and_is_manual(tmp_path: Path) -> None:
    res = _build(tmp_path, [summary_task("P", mode="sometimes"), summary_task("C", parent="P")])
    assert "bad_completion_mode" in _codes(res.report.warnings)
    assert {t.task_id: t.completion_mode for t in res.tasks}["P"] == MANUAL


def test_strict_import_fails_on_parent_problem(tmp_path: Path) -> None:
    res = _build(tmp_path, [summary_task("C", parent="NOPE")], strict=True)
    assert not res.report.ok and "parent problems" in res.report.fatal and res.tasks == []


def test_header_names_come_from_settings(tmp_path: Path, monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setenv("PLAN_PARENT_COLUMN", "Summary ID")
    monkeypatch.setenv("PLAN_COMPLETION_MODE_COLUMN", "Close Mode")
    headers = BASE_HEADERS + NEW_HEADERS + ["Summary ID", "Close Mode"]
    rows = [{**summary_task("P", duration=None), "Close Mode": "Auto"}, {**summary_task("C"), "Summary ID": "P"}]
    settings = Settings()
    res = _build(tmp_path, rows, headers=headers, source=lambda p: make_plan_source(settings, p))
    assert {t.task_id: (t.parent_id, t.completion_mode) for t in res.tasks} == {"P": (None, AUTO), "C": ("P", MANUAL)}


def test_old_layout_has_no_new_optional_column_note(tmp_path: Path) -> None:
    res = _build(tmp_path, [summary_task("A")], headers=BASE_HEADERS + NEW_HEADERS)
    notes = " ".join(w.message for w in res.report.warnings if w.code == "source_note")
    assert "Parent Task ID" not in notes and "Completion Mode" not in notes
    assert res.tasks[0].parent_id is None and res.tasks[0].completion_mode == MANUAL
