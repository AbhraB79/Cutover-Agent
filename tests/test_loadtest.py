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


# --- fake classifier -------------------------------------------------------------------------------------

from cutover.tools.loadtest.fake_llm import BODIES, DelayModel, intent_for, make_llm  # noqa: E402


def _classify(llm, body):
    return llm.classify_reply(task_id="LT00001", task_name="Load test task", subject="Re: [CUT:LT00001]", body=body)


@pytest.mark.parametrize("mode", ["simple", "sdk"])
def test_fake_reads_the_intent_from_the_body_and_quotes_it(mode):
    llm = make_llm(mode, Settings(database_url="sqlite://"), DelayModel(), sleep=lambda _s: None)
    for intent, body in BODIES.items():
        res = _classify(llm, body)
        assert res.error is None and res.classification.intent == intent == intent_for(body)
        assert res.classification.evidence_quote in body
    assert llm.stats.calls == llm.stats.attempts == len(BODIES)


def test_sdk_mode_goes_through_the_real_retry_path():
    """error_rate 1.0: every attempt is a retryable 529, so the real client tries LLM_MAX_RETRIES + 1 times and
    returns an error result (the handler then holds the task)."""
    settings = Settings(database_url="sqlite://", llm_max_retries=3)
    llm = make_llm("sdk", settings, DelayModel(), error_rate=1.0, sleep=lambda _s: None)
    res = _classify(llm, BODIES["COMPLETED"])
    assert res.classification is None and "529" in res.error
    assert llm.stats.calls == 1 and llm.stats.attempts == 4 and llm.stats.errors == 1


def test_sdk_timeouts_sleep_the_configured_timeout():
    slept = []
    settings = Settings(database_url="sqlite://", llm_max_retries=0, llm_timeout_seconds=7)
    llm = make_llm("sdk", settings, DelayModel(), timeout_rate=1.0, sleep=slept.append)
    res = _classify(llm, BODIES["COMPLETED"])
    assert res.error == "APITimeoutError" and slept == [7]


def test_delay_model_constant_and_lognormal():
    import random

    rng = random.Random(1)
    assert DelayModel(2.0).sample(rng) == 2.0 and DelayModel(2.0, 1.0).sample(rng) == 2.0
    samples = sorted(DelayModel(3.0, 6.0).sample(rng) for _ in range(20000))
    mean, p95 = sum(samples) / len(samples), samples[int(0.95 * len(samples))]
    assert 2.7 < mean < 3.3 and 5.4 < p95 < 6.6 and min(samples) > 0
    with pytest.raises(ValueError):
        DelayModel(-1)


def test_invalid_rates_are_refused():
    with pytest.raises(ValueError):
        make_llm("sdk", Settings(database_url="sqlite://"), DelayModel(), error_rate=0.7, timeout_rate=0.5)
    with pytest.raises(ValueError):
        make_llm("other", Settings(database_url="sqlite://"), DelayModel())
