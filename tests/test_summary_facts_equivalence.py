"""v0.32: the summary-facts loader reads 8 columns instead of whole Task rows. These tests pin that the facts,
THE Auto-summary set (summary.auto_ids, unchanged), decide_summaries and apply_summaries are exactly what the
v0.28 loader gave, on generated plans, nested summaries and edge cases, and that a reply's own status change is
seen inside its transaction (autoflush; no session in the code turns it off).

tasks.removed and tasks.completion_mode are NOT NULL in the database, so there are no NULL cases to cover
(test_no_null_removed_or_completion_mode pins that); an empty completion mode is covered.
"""

from __future__ import annotations

import random
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from cutover.adapters.mail_mock import MockMailProvider, simulate_reply
from cutover.adapters.plan_excel import make_plan_source
from cutover.config import Settings
from cutover.db import Event, Task, init_db, make_engine
from cutover.engine import summary
from cutover.engine.handlers import process_replies
from cutover.engine.notifier import notify_ready
from cutover.engine.plan_store import run_import
from cutover.engine.status import BLOCKED, COMPLETED, IN_PROGRESS, NOT_STARTED, ON_HOLD_MANAGER, READY_NOTIFIED
from cutover.engine.summary import SummaryFacts, apply_summaries, auto_ids, auto_summary_ids, decide_summaries
from cutover.tools.loadtest.plan_gen import PlanSpec
from cutover.tools.loadtest.plan_gen import write_plan as write_generated_plan
from llm_fakes import FakeLLM
from plan_helpers import SUMMARY_HEADERS, FixedClock, auto_parent_plan, summary_task, write_plan

TZ = ZoneInfo("Asia/Kolkata")
T0 = datetime(2026, 1, 10, 6, 0, tzinfo=TZ)
STATUSES = [NOT_STARTED, READY_NOTIFIED, IN_PROGRESS, BLOCKED, ON_HOLD_MANAGER, COMPLETED, "completed"]


def old_load_summary_facts(s: Session) -> dict[str, SummaryFacts]:
    """The v0.28 loader, verbatim (whole ORM rows): the reference the new loader must equal."""
    return {t.task_id: SummaryFacts(t.task_id, t.status, t.parent_id, t.completion_mode or "Manual",
                                    bool(t.quarantined), t.actual_end_utc, t.auto_completed_sim_utc is not None,
                                    t.sheet_row or 0)
            for t in s.scalars(select(Task).where(Task.removed.is_(False)))}


def assert_same_facts(new: dict[str, SummaryFacts], old: dict[str, SummaryFacts]) -> None:
    assert new.keys() == old.keys()
    for tid in old:
        assert new[tid] == old[tid], tid
        a, b = new[tid].actual_end, old[tid].actual_end
        assert (a is None) == (b is None) and (a is None or a.tzinfo == b.tzinfo), tid  # tz included
        assert type(new[tid].sheet_row) is type(old[tid].sheet_row), tid


def assert_equivalent(engine) -> None:  # noqa: ANN001
    with Session(engine) as s:
        new, old = summary.load_summary_facts(s), old_load_summary_facts(s)
        assert_same_facts(new, old)
        assert auto_summary_ids(s) == auto_ids(old)
        assert decide_summaries(new) == decide_summaries(old)


def _db(tmp_path: Path, plan: Path) -> tuple:
    settings = Settings(database_url=f"sqlite:///{tmp_path / 'db.sqlite'}", plan_path=str(plan))
    engine = make_engine(settings.database_url)
    init_db(engine)
    report = run_import(engine, make_plan_source(settings), settings, FixedClock(T0), actor="test")
    assert report.ok and not report.errors, report.errors[:3]
    return engine, settings


def scramble(engine, seed: int) -> None:  # noqa: ANN001
    """Random but seeded state: statuses, quarantine, actual ends, auto-completed marks, removed rows."""
    rng = random.Random(seed)
    with Session(engine) as s, s.begin():
        for t in s.scalars(select(Task).order_by(Task.task_id)):
            t.status = rng.choice(STATUSES)
            t.quarantined = rng.random() < 0.05
            t.actual_end_utc = (datetime(2026, 1, 10, 0, 0) + timedelta(minutes=rng.randrange(600))
                                if rng.random() < 0.5 else None)
            t.auto_completed_sim_utc = datetime(2026, 1, 10, 3, 0) if rng.random() < 0.3 else None
            t.removed = rng.random() < 0.05


# --- generated plans ------------------------------------------------------------------------------------


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_generated_plans_with_summaries(tmp_path, seed):
    plan = tmp_path / "plan.xlsx"
    write_generated_plan(plan, PlanSpec(tasks=300, streams=4, summaries=15, summary_children=4, seed=seed))
    engine, _ = _db(tmp_path, plan)
    assert_equivalent(engine)  # as imported
    with Session(engine) as s:
        assert len(auto_summary_ids(s)) == 15
    scramble(engine, seed)
    assert_equivalent(engine)  # after random state
    engine.dispose()


# --- nested summaries and edge cases -------------------------------------------------------------------------


def nested_plan_rows() -> list[dict]:
    rows = [
        summary_task("A", "Top Auto", mode="Auto", duration=None, email=None),
        summary_task("B", "Nested Auto", parent="A", mode="Auto", duration=None, email=None),
        summary_task("D", parent="B", start="2026-01-10 06:00"),
        summary_task("E", parent="B", preds="D"),
        summary_task("C", parent="A", preds="E"),
        summary_task("M", "Manual parent", mode="Manual", duration=None, email=None),
        summary_task("N", parent="M", start="2026-01-10 06:00"),
        summary_task("K", "Auto under Manual", parent="M", mode="Auto", duration=None, email=None),
        summary_task("L", parent="K", start="2026-01-10 06:00"),
        summary_task("X", "Auto without children", mode="Auto", duration="1h"),
        summary_task("R", "Auto whose children get removed", mode="Auto", duration=None, email=None),
        summary_task("R1", parent="R", start="2026-01-10 06:00"),
        summary_task("R2", parent="R", start="2026-01-10 06:00"),
        summary_task("G", "Auto that gets removed", mode="Auto", duration=None, email=None),
        summary_task("G1", parent="G", start="2026-01-10 06:00"),
        summary_task("Q", "Quarantined Auto", mode="Auto", duration=None, email=None),
        summary_task("Q1", parent="Q", start="2026-01-10 06:00"),
        summary_task("Z", "Mode cases", mode="Auto", duration=None, email=None),
        summary_task("Z1", parent="Z", start="2026-01-10 06:00"),
        summary_task("Y", "Orphan child later", start="2026-01-10 06:00"),
    ]
    return rows


@pytest.fixture
def nested(tmp_path):
    plan = write_plan(tmp_path / "plan.xlsx", nested_plan_rows(), headers=SUMMARY_HEADERS)
    engine, settings = _db(tmp_path, plan)
    yield engine, settings
    engine.dispose()


def _edit(engine, **changes) -> None:  # noqa: ANN001
    """changes: task_id -> {column: value}, written directly (cases an import never produces included)."""
    with Session(engine) as s, s.begin():
        for tid, cols in changes.items():
            t = s.get(Task, tid)
            for k, v in cols.items():
                setattr(t, k, v)


def test_nested_as_imported(nested):
    engine, _ = nested
    assert_equivalent(engine)
    with Session(engine) as s:
        assert auto_summary_ids(s) == {"A", "B", "K", "R", "G", "Q", "Z"}  # X has no child; M is Manual


@pytest.mark.parametrize("case", [
    {"R1": {"removed": True}},                                   # one child removed
    {"R1": {"removed": True}, "R2": {"removed": True}},          # all children removed -> not a summary
    {"G": {"removed": True}},                                    # removed parent, child keeps its link
    {"Z": {"completion_mode": ""}},                              # empty mode -> Manual
    {"Z": {"completion_mode": "auto"}},                          # lower case: not Auto (unchanged rule)
    {"Y": {"parent_id": "NOPE"}},                                # child of an unknown parent
    {"Q": {"quarantined": True}, "Q1": {"status": COMPLETED}},   # quarantined summary
    {"A": {"sheet_row": None}, "D": {"sheet_row": None}},        # missing sheet row
    {"D": {"status": COMPLETED, "actual_end_utc": datetime(2026, 1, 10, 1, 0)},
     "E": {"status": COMPLETED, "actual_end_utc": datetime(2026, 1, 10, 2, 0)},
     "C": {"status": COMPLETED}},                                # nested bottom-up completion
    {"B": {"status": COMPLETED, "auto_completed_sim_utc": datetime(2026, 1, 10, 3, 0)},
     "D": {"status": IN_PROGRESS}},                              # reopened child of an auto-completed summary
    {"K": {"status": ON_HOLD_MANAGER}, "L": {"status": COMPLETED}},  # the Cutover Manager's hold
    {"L": {"status": "completed"}},                              # status spelling variant
])
def test_nested_edge_cases(nested, case):
    engine, _ = nested
    _edit(engine, **case)
    assert_equivalent(engine)


def test_apply_summaries_writes_the_same_rows_and_events(tmp_path, monkeypatch):
    """Two identical databases: one applies with the new loader, one with the v0.28 loader."""
    results = []
    for name, loader in (("new", None), ("old", old_load_summary_facts)):
        d = tmp_path / name
        d.mkdir()
        engine, _ = _db(d, write_plan(d / "plan.xlsx", nested_plan_rows(), headers=SUMMARY_HEADERS))
        _edit(engine, D={"status": COMPLETED, "actual_end_utc": datetime(2026, 1, 10, 1, 0)},
              E={"status": COMPLETED, "actual_end_utc": datetime(2026, 1, 10, 2, 0)}, C={"status": COMPLETED},
              N={"status": COMPLETED}, L={"status": COMPLETED},
              Q={"quarantined": True}, Q1={"status": COMPLETED})
        with Session(engine) as s:
            first_event = max(s.scalars(select(Event.id)), default=0)
        with monkeypatch.context() as m:
            if loader is not None:
                m.setattr(summary, "load_summary_facts", loader)
            with Session(engine) as s, s.begin():
                actions = apply_summaries(s, FixedClock(T0 + timedelta(hours=1)))
        with Session(engine) as s:
            rows = {t.task_id: (t.status, t.percent_complete, t.actual_end_utc, t.auto_completed_sim_utc)
                    for t in s.scalars(select(Task))}
            events = [(e.actor, e.event_type, e.entity_id, e.before_json, e.after_json, e.reason)
                      for e in s.scalars(select(Event).where(Event.id > first_event).order_by(Event.id))]
        results.append((actions, rows, events))
        engine.dispose()
    (a_new, r_new, e_new), (a_old, r_old, e_old) = results
    assert a_new == a_old and {a.task_id for a in a_new} == {"B", "A", "K"}
    assert r_new == r_old and e_new == e_old


def test_no_null_removed_or_completion_mode(nested):
    from sqlalchemy.exc import IntegrityError

    engine, _ = nested
    for col in ("removed", "completion_mode"):
        with pytest.raises(IntegrityError), Session(engine) as s, s.begin():
            setattr(s.get(Task, "Z"), col, None)


# --- the same transaction ------------------------------------------------------------------------------------


def test_uncommitted_change_in_the_session_is_seen(nested):
    engine, _ = nested
    with Session(engine) as s:
        s.get(Task, "L").status = COMPLETED  # pending, not flushed, not committed
        new, old = summary.load_summary_facts(s), old_load_summary_facts(s)
        assert new["L"].status == old["L"].status == COMPLETED  # autoflush before the query
        assert decide_summaries(new) == decide_summaries(old) and decide_summaries(new)[0].task_id == "K"
        s.rollback()
    with Session(engine) as s:
        assert s.get(Task, "L").status != COMPLETED  # nothing was committed


def test_reply_path_sees_its_own_status_change_inside_the_transaction(tmp_path, monkeypatch):
    """Through the real handle_reply: the child's COMPLETED (not yet committed) is what apply_summaries reads,
    so the parent completes in the same transaction."""
    rows = auto_parent_plan(1)
    plan = write_plan(tmp_path / "plan.xlsx", rows, headers=SUMMARY_HEADERS)
    settings = Settings(database_url=f"sqlite:///{tmp_path / 'db.sqlite'}", plan_path=str(plan),
                        allowlist_emails="ann@example.com", cutover_manager_email="cm@example.com")
    engine = make_engine(settings.database_url)
    init_db(engine)
    clock = FixedClock(T0)
    assert run_import(engine, make_plan_source(settings), settings, clock, actor="test").ok
    mail = MockMailProvider(engine, clock)
    notify_ready(engine, mail, settings, clock)
    with Session(engine) as s:
        assert s.get(Task, "C01").status == READY_NOTIFIED
    simulate_reply(engine, clock, "C01", "ann@example.com", "DONE, all good")

    seen: list[tuple[str, str]] = []
    real = summary.load_summary_facts

    def spy(s):  # noqa: ANN001, ANN202
        facts = real(s)
        with Session(engine) as other:  # a separate connection sees only committed data
            committed = other.get(Task, "C01").status
        seen.append((facts["C01"].status, committed))
        return facts

    monkeypatch.setattr(summary, "load_summary_facts", spy)
    clock.dt = T0 + timedelta(minutes=30)
    report = process_replies(engine, mail, FakeLLM(), settings, clock)
    assert ("C01", "COMPLETE") in report.processed
    assert (COMPLETED, READY_NOTIFIED) in seen  # the loader saw the uncommitted change of its own transaction
    with Session(engine) as s:
        assert s.get(Task, "P").status == COMPLETED and s.get(Task, "C01").status == COMPLETED
        assert s.scalar(select(Event.id).where(Event.actor == summary.ACTOR, Event.entity_id == "P")) is not None
    engine.dispose()
