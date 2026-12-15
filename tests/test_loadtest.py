"""v0.31 load-test harness: generator, fake classifier, runner (small sizes, seconds)."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import openpyxl
import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from cutover.adapters.plan_excel import make_plan_source
from cutover.config import Settings
from cutover.db import Task, TaskDep, init_db, make_engine
from cutover.engine.plan_store import run_import
from cutover.tools.loadtest.plan_gen import PlanSpec, generate, write_plan
from plan_helpers import FixedClock

TZ = ZoneInfo("Europe/Berlin")


def _import(tmp_path, spec):
    plan = tmp_path / "plan.xlsx"
    shape = write_plan(plan, spec)
    settings = Settings(database_url=f"sqlite:///{tmp_path / 'db.sqlite'}", plan_path=str(plan), timezone="Europe/Berlin")
    engine = make_engine(settings.database_url)
    init_db(engine)
    report = run_import(engine, make_plan_source(settings), settings, FixedClock(datetime(2026, 12, 5, 8, tzinfo=TZ)),
                        actor="test")
    return engine, report, shape


# --- generator -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("spec", [PlanSpec(tasks=300, seed=3), PlanSpec(tasks=240, summaries=6, summary_children=4)])
def test_generated_plan_imports_without_errors_and_matches_its_shape(tmp_path, spec):
    engine, report, shape = _import(tmp_path, spec)
    assert report.ok and not report.errors and not report.quarantined, (report.fatal, report.errors[:3])
    with Session(engine) as s:
        assert s.scalar(select(func.count()).select_from(Task)) == shape.tasks
        assert s.scalar(select(func.count()).select_from(TaskDep)) == shape.edges
        no_preds = s.scalar(select(func.count()).select_from(Task).where(
            Task.predecessors_raw.is_(None), Task.completion_mode.is_not("Auto")))
    assert shape.work_tasks == spec.tasks and shape.summary_parents == spec.summaries
    assert shape.tasks == spec.tasks + spec.summaries
    assert no_preds == shape.independent


def test_counts_and_structure_follow_the_spec():
    spec = PlanSpec(tasks=1200, streams=6, lanes=4, independent=0.25, cross_every=50, seed=11)
    _, rows, shape = generate(spec)
    assert shape.tasks == len(rows) == 1200
    assert shape.independent >= round(1200 * 0.25)  # chosen ones + lane heads that got no other link
    assert len({r["Stream"] for r in rows}) == 6
    assert len(set(shape.task_ids)) == 1200
    ids = {r["Task ID"] for r in rows}
    order = {r["Task ID"]: n for n, r in enumerate(rows)}
    for r in rows:  # every predecessor exists and comes earlier: the plan is a DAG in plan order
        for p in (r["Predecessors"] or "").split(","):
            if p:
                assert p in ids and order[p] < order[r["Task ID"]]
    assert 1 < shape.max_depth <= 1200 // 6 // 4 + 1 + 1200 // 50  # lanes chain, plus cross-links at most


def test_same_seed_same_cells_other_seed_differs(tmp_path):
    a, b, c = tmp_path / "a.xlsx", tmp_path / "b.xlsx", tmp_path / "c.xlsx"
    write_plan(a, PlanSpec(tasks=200, seed=5))
    write_plan(b, PlanSpec(tasks=200, seed=5))
    write_plan(c, PlanSpec(tasks=200, seed=6))

    def cells(path):
        wb = openpyxl.load_workbook(path)
        return [[cell.value for cell in row] for ws in wb.worksheets for row in ws.iter_rows()]

    assert cells(a) == cells(b)
    assert cells(a) != cells(c)


def test_invalid_specs_are_refused():
    with pytest.raises(ValueError):
        PlanSpec(tasks=0)
    with pytest.raises(ValueError):
        PlanSpec(independent=1.5)
    with pytest.raises(ValueError):
        PlanSpec(tasks=10, summaries=5, summary_children=5)
