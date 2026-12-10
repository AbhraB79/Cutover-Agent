"""feat-review-gate: a task is released (first email) only when its Reviewed value is Yes, on top of the
cutover-start gate and every existing rule. The gate sits in readiness.gate_reasons() (shared by the agent
and categories.classify()); only task_repo.release_gates() reads Reviewed. It applies only while
RELEASE_GATE_REVIEWED is on AND the last imported plan has a Reviewed column (app_state
plan_has_reviewed_column): an old plan layout never stalls. Driven through the real agent tick().

Plan (CUTOVER_START 2026-12-05 08:00 Asia/Kolkata):
  R01..R04  Reviewed Yes, independent        (R03, R04 are children of the Auto summary U01)
  N01       Reviewed No, independent
  N02       Reviewed blank, independent
  S01       Reviewed Yes, after N01          (an unreviewed predecessor holds it)
  U01       Auto summary of R03, R04 (Reviewed No: never emailed anyway, never counted)
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import streamlit as st
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from cutover.adapters.chat_mock import MockChatProvider
from cutover.adapters.llm import ToolCall
from cutover.adapters.mail_mock import MockMailProvider, simulate_reply
from cutover.adapters.plan_excel import make_plan_source
from cutover.agent.main import tick
from cutover.db import (
    AppState,
    ChatPost,
    Event,
    Message,
    MockChat,
    Notification,
    Task,
    current_cycle_id,
    get_state,
    init_db,
    make_engine,
)
from cutover.engine import followups
from cutover.engine.access import make_principal
from cutover.engine.categories import DESCRIPTION, Category
from cutover.engine.chat import ToolBox
from cutover.engine.notifier import KIND_READY, notify_ready
from cutover.engine.plan_store import REVIEWED_COLUMN_KEY, run_import
from cutover.engine.queries import awaiting_review, forecast_kpis, kpis, snapshot, work_rows
from cutover.engine.readiness import AWAITING_REVIEW, CUTOVER_START_NOT_REACHED
from cutover.engine.status import COMPLETED, NOT_STARTED, ON_HOLD_MANAGER, READY_NOTIFIED
from cutover.engine.task_repo import override_status, release_gates
from cutover.ui.dashboard_header import build_header
from llm_fakes import FakeLLM, result
from plan_helpers import SUMMARY_HEADERS, FixedClock, write_plan
from test_followup_runner import IST, T1, T2, at, settings

HEADERS = SUMMARY_HEADERS + ["Reviewed"]
REVIEWED = ["R01", "R02", "R03", "R04"]


def _r(tid, reviewed, email=T1, *, preds=None, parent=None, mode=None, dur="1h"):
    return {"Task ID": tid, "Task Name": f"Task {tid}", "System Details": "S4", "Cutover Phase": "Tech Cutover",
            "Stream": "Basis", "Primary Email": email, "Backup Email": T2 if email == T1 else None,
            "Assigned To": "Asha" if email else None, "Predecessors": preds, "Duration": dur,
            "Status": "Not Started", "Parent Task ID": parent, "Completion Mode": mode, "Reviewed": reviewed}


def rows(**override):
    out = [_r("R01", "Yes"), _r("R02", "Y", T2), _r("R03", "True", parent="U01"), _r("R04", 1, T2, parent="U01"),
           _r("N01", "No"), _r("N02", None, T2), _r("S01", "Yes", T2, preds="N01"),
           _r("U01", "No", None, mode="Auto", dur=None)]
    for r in out:
        if r["Task ID"] in override:
            r["Reviewed"] = override[r["Task ID"]]
    return out


def gate_settings(**kw):
    kw.setdefault("cutover_start", "2026-12-05 08:00")
    kw.setdefault("teams_chat_overdue_min", 1)
    return settings(**kw)


def build(tmp_path, st, plan_rows=None, headers=HEADERS):
    path = write_plan(tmp_path / "plan.xlsx", plan_rows or rows(), headers=headers)
    engine = make_engine(f"sqlite:///{tmp_path / 'db.sqlite'}")
    init_db(engine)
    clock = FixedClock(at(7))
    assert run_import(engine, make_plan_source(st, path), st, clock, actor="test").ok
    return engine, clock, path


@pytest.fixture
def env(tmp_path):
    st_ = gate_settings()
    engine, clock, path = build(tmp_path, st_)
    yield engine, clock, st_, path
    engine.dispose()


_loop = iter(range(1, 10_000))


def agent(engine, clock, st_, when=None):
    if when is not None:
        clock.dt = when
    tick(engine, clock, st_, next(_loop), mailer=MockMailProvider(engine, clock), chat=MockChatProvider(engine, clock))


def notified(engine) -> list[str]:
    with Session(engine) as s:
        return sorted(s.scalars(select(Notification.task_id).where(Notification.kind == KIND_READY)))


def assignee_traffic(engine) -> dict:
    with Session(engine) as s:
        return {"emails": s.scalar(select(func.count()).select_from(Message).where(
                    Message.direction == "out", Message.to_addr.in_((T1, T2)))),
                "teams_posts": s.scalar(select(func.count()).select_from(ChatPost)),
                "teams_chats": s.scalar(select(func.count()).select_from(MockChat))}


def status(engine, tid) -> str:
    with Session(engine) as s:
        return s.get(Task, tid).status


def reimport(engine, clock, st_, path, plan_rows, headers=HEADERS):
    write_plan(path, plan_rows, headers=headers)
    assert run_import(engine, make_plan_source(st_, path), st_, clock, actor="test").ok


def snap_rows(engine, st_, now, role="Cutover Manager"):
    with Session(engine) as s:
        return snapshot(s, make_principal(s, role=role), now, st_).rows


# --- the gate ---------------------------------------------------------------------------------------------------


def test_both_gates_before_the_start_nothing_after_it_only_reviewed_tasks(env):
    engine, clock, st_, _ = env
    agent(engine, clock, st_, at(7, 30))
    assert notified(engine) == [] and assignee_traffic(engine) == {"emails": 0, "teams_posts": 0, "teams_chats": 0}
    agent(engine, clock, st_, at(8))
    assert notified(engine) == REVIEWED
    for when in (at(9), at(12), at(16), at(8, day=6)):  # N01/N02 overdue long after the start: still nothing
        agent(engine, clock, st_, when)
    assert notified(engine) == REVIEWED
    assert {status(engine, t) for t in ("N01", "N02", "S01")} == {NOT_STARTED}
    with Session(engine) as s:  # no Teams chat or follow-up for a task that was never released
        chats = set(s.scalars(select(MockChat.task_id)))
    assert not chats & {"N01", "N02", "S01"}


def test_yes_is_released_once_and_the_step_is_idempotent(env):
    engine, clock, st_, _ = env
    agent(engine, clock, st_, at(8))
    agent(engine, clock, st_, at(8))
    clock.dt = at(8, 1)
    assert notify_ready(engine, MockMailProvider(engine, clock), st_, clock).sent == []
    assert notified(engine) == REVIEWED and assignee_traffic(engine)["emails"] == len(REVIEWED)


def test_no_to_yes_by_reimport_is_audited_and_released_on_the_next_loop(env):
    engine, clock, st_, path = env
    agent(engine, clock, st_, at(8, 30))
    with Session(engine) as s:
        cycle = current_cycle_id(s)
    reimport(engine, clock, st_, path, rows(N01="Yes"))
    with Session(engine) as s:
        ev = s.scalars(select(Event).where(Event.event_type == "task_plan_updated", Event.entity_id == "N01")).one()
        assert '"review_status": "No"' in ev.before_json and '"review_status": "Yes"' in ev.after_json
        assert s.get(Task, "N01").status == NOT_STARTED and current_cycle_id(s) == cycle  # nothing reset
    agent(engine, clock, st_, at(8, 35))
    assert "N01" in notified(engine) and "N02" not in notified(engine)
    assert "S01" not in notified(engine)  # its predecessor is released, not done
    override_status(engine, None, "N01", COMPLETED, "done", actor="manager", clock=clock, settings=st_)
    agent(engine, clock, st_, at(8, 40))
    assert "S01" in notified(engine)  # the reviewed successor follows as soon as N01 is done


def test_an_unreviewed_predecessor_holds_its_successor(env):
    engine, clock, st_, _ = env
    agent(engine, clock, st_, at(12))
    row = {r.task_id: r for r in snap_rows(engine, st_, at(12))}["S01"]
    assert row.group == Category.WAITING and "waiting on N01" in row.category_note
    assert AWAITING_REVIEW not in row.category_note and not row.awaiting_review  # S01 itself is reviewed


def test_a_reply_for_a_held_task_goes_to_on_hold_manager_as_today(env):
    from cutover.engine.handlers import process_replies

    engine, clock, st_, _ = env
    agent(engine, clock, st_, at(9))
    simulate_reply(engine, clock, "N01", T1, "DONE")
    process_replies(engine, MockMailProvider(engine, clock), FakeLLM(result("COMPLETED", 0.97, evidence_quote="DONE")),
                    st_, clock, None)
    assert status(engine, "N01") == ON_HOLD_MANAGER


def test_notified_or_completed_tasks_are_never_taken_back(env):
    engine, clock, st_, path = env
    agent(engine, clock, st_, at(8))
    override_status(engine, None, "R02", COMPLETED, "done", actor="manager", clock=clock, settings=st_)
    reimport(engine, clock, st_, path, rows(R01="No", R02="No"))
    agent(engine, clock, st_, at(9, 30))
    assert status(engine, "R01") == READY_NOTIFIED and status(engine, "R02") == COMPLETED
    with Session(engine) as s:
        f = followups.load_facts(s, IST, ["R01"], settings=st_)["R01"]
    assert followups.ineligible_reason(f) is None  # its follow-up ladder still applies
    groups = {r.task_id: r.group for r in snap_rows(engine, st_, at(9, 30))}
    assert groups["R01"] == Category.READY_NOTIFIED and groups["R02"] == Category.COMPLETED
    assert notified(engine) == REVIEWED  # no second email


# --- when the gate does not apply -----------------------------------------------------------------------------


def test_gate_off_gives_the_old_behaviour(tmp_path):
    st_ = gate_settings(release_gate_reviewed=False)
    engine, clock, _ = build(tmp_path, st_)
    agent(engine, clock, st_, at(8))
    assert notified(engine) == sorted([*REVIEWED, "N01", "N02"])
    with Session(engine) as s:
        assert release_gates(s, st_).unreviewed is None
    engine.dispose()


def test_a_plan_without_a_reviewed_column_is_never_gated(tmp_path):
    st_ = gate_settings()
    old = [{k: v for k, v in r.items() if k != "Reviewed"} for r in rows()]
    engine, clock, _ = build(tmp_path, st_, old, headers=SUMMARY_HEADERS)
    with Session(engine) as s:
        assert get_state(s, REVIEWED_COLUMN_KEY) == "false" and release_gates(s, st_).unreviewed is None
        assert {t.review_status for t in s.scalars(select(Task))} == {"No"}  # stored as No, yet not held
    agent(engine, clock, st_, at(8))
    assert notified(engine) == sorted([*REVIEWED, "N01", "N02"])
    engine.dispose()


def test_the_old_layout_sample_plan_is_never_gated(tmp_path, sample_copy):
    out = {}
    for gate in (True, False):
        st_ = gate_settings(release_gate_reviewed=gate)
        d = tmp_path / str(gate)
        d.mkdir()
        engine = make_engine(f"sqlite:///{d / 'db.sqlite'}")
        init_db(engine)
        clock = FixedClock(at(7))
        run_import(engine, make_plan_source(st_, sample_copy), st_, clock, actor="test")
        with Session(engine) as s:
            assert get_state(s, REVIEWED_COLUMN_KEY) == "false"
        agent(engine, clock, st_, at(8))
        rows_ = snap_rows(engine, st_, at(8))
        assert awaiting_review(rows_) == 0
        out[gate] = ({r.task_id: (r.group, r.category_note) for r in rows_}, notified(engine))
        engine.dispose()
    assert len(out[True][0]) == 65 and out[True] == out[False]  # the sample plan: gate on == gate off


def test_a_database_without_the_key_is_not_gated(env):
    engine, clock, st_, _ = env
    with Session(engine) as s, s.begin():  # an older database: imported before feat-review-gate
        s.execute(delete(AppState).where(AppState.key == REVIEWED_COLUMN_KEY))
    agent(engine, clock, st_, at(8))
    assert notified(engine) == sorted([*REVIEWED, "N01", "N02"])


def test_a_reimport_without_the_column_lifts_the_gate(env):
    engine, clock, st_, path = env
    agent(engine, clock, st_, at(8))
    reimport(engine, clock, st_, path, [{k: v for k, v in r.items() if k != "Reviewed"} for r in rows()],
             headers=SUMMARY_HEADERS)
    agent(engine, clock, st_, at(8, 5))
    assert {"N01", "N02"} <= set(notified(engine))


# --- what people see ------------------------------------------------------------------------------------------


def test_categories_before_and_after_the_start_with_totals(env):
    engine, clock, st_, _ = env
    before = snap_rows(engine, st_, at(7))
    work = work_rows(before)
    assert {r.group for r in work} == {Category.WAITING}
    n01 = next(r for r in work if r.task_id == "N01")
    assert CUTOVER_START_NOT_REACHED in n01.category_note and AWAITING_REVIEW in n01.category_note
    with Session(engine) as s:
        total = s.scalar(select(func.count()).select_from(Task).where(Task.removed.is_(False)))
    assert kpis(before)["total"] == total - 1 == len(work)  # minus the one Auto summary task
    agent(engine, clock, st_, at(8))
    after = snap_rows(engine, st_, at(8))
    groups = {r.task_id: (r.group, r.category_note) for r in work_rows(after)}
    assert groups["N01"] == (Category.WAITING, AWAITING_REVIEW) and groups["N02"] == (Category.WAITING,
                                                                                       AWAITING_REVIEW)
    assert all(groups[t][0] == Category.READY_NOTIFIED for t in REVIEWED)
    k = kpis(after)
    assert sum(k[str(c)] for c in Category) == k["total"] == total - 1
    assert awaiting_review(after) == 2  # N01, N02 (S01 waits on N01; U01 is a summary)
    assert "awaiting review" in DESCRIPTION[Category.WAITING]


def test_the_chat_reports_the_awaiting_review_count(env):
    engine, clock, st_, _ = env
    for role in ("Leadership", "Cutover Manager"):
        with Session(engine) as s:
            p = make_principal(s, role=role)
            box = ToolBox(snapshot(s, p, at(8), st_), st_)
        scope = json.loads(box.execute(ToolCall("t1", "my_scope", {}))[0])["data"]
        summary = json.loads(box.execute(ToolCall("t2", "progress_summary", {"group_by": "phase"}))[0])["data"]
        assert scope["tasks_awaiting_review"] == 2 and summary["overall"]["awaiting_review"] == 2


def test_the_forecast_note_appears_only_when_tasks_await_review(env, tmp_path):
    engine, clock, st_, _ = env
    rows_ = snap_rows(engine, st_, at(8))
    with Session(engine) as s:
        fv = snapshot(s, make_principal(s, role="Leadership"), at(8), st_).forecast
    note = build_header(kpis(rows_), forecast_kpis(rows_), fv, IST).forecast.note
    assert "2 tasks awaiting review: the forecast assumes they are released now." in note
    st_off = gate_settings(release_gate_reviewed=False)
    rows_off = snap_rows(engine, st_off, at(8))
    assert forecast_kpis(rows_off)["awaiting_review"] == 0
    assert "awaiting review" not in build_header(kpis(rows_off), forecast_kpis(rows_off), fv, IST).forecast.note


# --- the Readiness page caption (Streamlit AppTest) -----------------------------------------------------------


@pytest.fixture
def ui(tmp_path, monkeypatch):
    from cutover.clock import SimulatedClock
    from cutover.config import get_settings

    path = write_plan(tmp_path / "plan.xlsx", rows(), headers=HEADERS)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'ui.db'}")
    monkeypatch.setenv("PLAN_PATH", str(path))
    monkeypatch.setenv("ALLOWLIST_EMAILS", f"{T1},{T2}")
    get_settings.cache_clear()
    st.cache_resource.clear()
    s = get_settings()
    engine = make_engine(s.database_url)
    init_db(engine)
    run_import(engine, make_plan_source(s, path), s, SimulatedClock(engine, s.tz), actor="test")
    yield engine
    engine.dispose()
    get_settings.cache_clear()
    st.cache_resource.clear()


def test_the_readiness_page_shows_the_awaiting_review_count(ui):
    from ui_helpers import manager

    page = str(Path(__file__).resolve().parents[1] / "src" / "cutover" / "ui" / "views" / "readiness.py")
    at_ = manager(page).run()
    assert not at_.exception
    captions = [c.value for c in at_.caption]
    assert any(c.startswith("2 tasks awaiting review") for c in captions), captions
