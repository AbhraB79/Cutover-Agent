"""v0.31 load-test harness: generator, fake classifier, runner (small sizes, seconds)."""

from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path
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


# --- runner (small end-to-end runs: seconds) ---------------------------------------------------------------

from cutover.tools.loadtest import runner  # noqa: E402
from cutover.tools.loadtest.burst import allocate, parse_mix  # noqa: E402
from cutover.tools.loadtest.measure import percentile  # noqa: E402

SMALL = PlanSpec(tasks=200, streams=4, independent=0.25, people=20, seed=3)
FAST = runner.Options(llm_mode="sdk", llm_delay=0.0)


def test_burst_end_to_end_small(tmp_path):
    res = runner.run("burst", tmp_path / "w", SMALL, FAST, replies=20, mix="COMPLETED=0.5,BLOCKED=0.25,UNCLEAR=0.25")
    m = res["median"]
    assert res["runs_count"] == 1 and m["replies"] == 20 and m["tasks"] == 200
    assert m["lost"] == 0 and m["duplicates"] == 0 and m["model_calls_per_reply"] == 1.0
    assert m["step_failures"] == 0 and m["queue_clear_s"] < 60 and m["reply_age_p95_s"] is not None
    decisions = res["runs"][0]["decisions"]
    assert decisions == {"COMPLETE": 10, "BLOCK": 5, "HOLD": 5}  # code decided from the fake's reading
    assert m["ready_emails_after_replies"] > 0  # completed tasks released successors, emailed in the same run


def test_idle_and_ready_wave_small(tmp_path):
    idle = runner.run("idle", tmp_path / "w", SMALL, FAST, ticks=2)["median"]
    assert idle["idle_tick_s"] > 0 and idle["snapshot_cm_s"] > 0 and idle["snapshot_assignee_s"] > 0
    wave = runner.run("ready-wave", tmp_path / "w", SMALL, FAST, repeat=2)
    assert wave["runs_count"] == 2 and wave["median"]["ready_emails"] >= 50  # 25 % independent at least
    assert wave["runs"][0]["ready_emails"] == wave["runs"][1]["ready_emails"]  # deterministic by seed


def test_race_between_agent_and_ui_button_never_duplicates(tmp_path, monkeypatch):
    # The "button" is a spawned process, which re-imports sys.modules["__main__"]. Earlier Streamlit UI tests
    # leave a page script there; a clean module stands in for pytest's own (the CLI's main is the harness).
    import types

    monkeypatch.setitem(sys.modules, "__main__", types.ModuleType("__main__"))
    opts = runner.Options(llm_mode="sdk", llm_delay=0.05)
    m = runner.run("race", tmp_path / "w", SMALL, opts, replies=10)["runs"][0]
    assert m.get("button_error") is None, m.get("button_error")
    assert m["replies"] == 10 and m["lost"] == 0 and m["duplicates"] == 0
    assert m["button_response_s"] > 0 and 1.0 <= m["model_calls_per_reply"] <= 2.0
    assert m["agent_model_calls"] + m["button_model_calls"] >= 10


def test_unsafe_work_dirs_and_real_providers_are_refused(tmp_path, monkeypatch):
    with pytest.raises(runner.RefusedError):
        runner.check_safe(Path("/data/loadtest"))
    with pytest.raises(runner.RefusedError):
        runner.check_safe(runner.SOURCE_ROOT / "cutover" / "x")
    monkeypatch.setenv("MAIL_PROVIDER", "imap_smtp")
    with pytest.raises(runner.RefusedError):
        runner.check_safe(tmp_path)


def test_mix_allocation_and_percentile():
    mix = parse_mix("COMPLETED=0.7,BLOCKED=0.2,UNCLEAR=0.1")
    got = allocate(10, mix, __import__("random").Random(1))
    assert sorted(got) == sorted(["COMPLETED"] * 7 + ["BLOCKED"] * 2 + ["UNCLEAR"])
    with pytest.raises(ValueError):
        parse_mix("DONE=1")
    assert percentile([1, 2, 3, 4], 50) == 2 and percentile([1, 2, 3, 4], 95) == 4 and percentile([], 50) is None


# --- command line and targets ------------------------------------------------------------------------------

import json  # noqa: E402

from cutover.tools.loadtest.__main__ import main as cli_main  # noqa: E402
from cutover.tools.loadtest.targets import DEFAULT_TARGETS, check, load_targets  # noqa: E402


def test_cli_writes_json_and_checks_targets(tmp_path, capsys):
    out = tmp_path / "r.json"
    args = ["burst", "--work", str(tmp_path / "w"), "--out", str(out), "--tasks", "120", "--streams", "3",
            "--people", "10", "--independent", "0.3", "--replies", "8", "--llm-delay", "0", "--check",
            "--commit", "abc123"]
    assert cli_main(args) in (0, 1)
    doc = json.loads(out.read_text())
    assert doc["meta"]["commit"] == "abc123" and doc["scenarios"]["burst"]["median"]["replies"] == 8
    assert {c["metric"] for c in doc["checks"]} >= {"lost", "duplicates", "model_calls_per_reply"}
    assert all(c["pass"] for c in doc["checks"] if c["metric"] in ("lost", "duplicates"))
    assert "queue cleared after" in capsys.readouterr().out


def test_cli_refuses_an_unsafe_work_dir(capsys):
    assert cli_main(["idle", "--work", "/data/loadtest"]) == 2
    assert "REFUSED" in capsys.readouterr().err


def test_targets_override_and_check(tmp_path):
    f = tmp_path / "t.json"
    f.write_text(json.dumps({"idle_tick_s": 9}))
    t = load_targets(str(f))
    assert t["idle_tick_s"] == 9 and t["lost"] == DEFAULT_TARGETS["lost"]
    f.write_text(json.dumps({"nonsense": 1}))
    with pytest.raises(ValueError):
        load_targets(str(f))
    rows = check({"idle": {"median": {"idle_tick_s": 3.0, "lost": 0}}}, DEFAULT_TARGETS)
    assert {(r["metric"], r["pass"]) for r in rows} == {("idle_tick_s", False), ("lost", True)}
