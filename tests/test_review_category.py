"""Phase 18 optional plan columns "Reviewed" and "Category".

Both are parsed (Reviewed Yes/No, never guessed as Yes), stored, audited on re-import and shown in reports.
Category changes NOTHING else. Reviewed is read ONLY by task_repo.release_gates() (feat-review-gate): with
RELEASE_GATE_REVIEWED on, a task is released only when it is Yes; no other rule reads it. So a plan with
Reviewed Yes everywhere (or with the gate off) behaves exactly like the same plan without the columns
(readiness categories, notifications, follow-ups, forecast). tests/test_review_gate.py covers the gate.
"""

from __future__ import annotations

import json
from datetime import datetime

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from cutover.adapters.mail_mock import MockMailProvider
from cutover.adapters.plan_excel import ExcelPlanSource, make_plan_source
from cutover.db import Event, Followup, Notification, Task, current_cycle_id, init_db, make_engine
from cutover.engine import control_requests as cr
from cutover.engine.access import Principal, Role
from cutover.engine.followups import process_followups
from cutover.engine.notifier import notify_ready
from cutover.engine.plan_import import REVIEWED_NO, REVIEWED_YES, parse_reviewed
from cutover.engine.plan_store import latest_import, run_import
from cutover.engine.queries import snapshot
from cutover.engine.test_lab import HANDLERS, validate_upload
from plan_helpers import BASE_HEADERS, NEW_HEADERS, FixedClock, write_plan
from test_followup_runner import MGR, T1, T2, at, settings as fu_settings

WITH_COLUMNS = BASE_HEADERS + NEW_HEADERS + ["Reviewed", "Category"]


def row(task_id, name, email=T1, preds=None, **extra):  # noqa: ANN001, ANN003, ANN201
    r = {"Task ID": task_id, "Task Name": name, "System Details": "S4", "Cutover Phase": "Tech Cutover",
         "Stream": "Basis", "Primary Email": email, "Assigned To": "Asha", "Predecessors": preds,
         "Start Date": datetime(2026, 12, 5), "Start Time": "08:00", "Duration": "2h", "Status": "Not Started"}
    r.update(extra)
    return r


# --- parsing ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["Yes", "yes", " YES ", "Y", "y", "True", "true", "1", True, 1, 1.0])
def test_reviewed_yes_variants(value):
    assert parse_reviewed(value) == REVIEWED_YES


@pytest.mark.parametrize("value", ["No", "no", " n ", "N", "False", "FALSE", "0", "", "   ", None, False, 0, 0.0])
def test_reviewed_no_variants_and_blank(value):
    assert parse_reviewed(value) == REVIEWED_NO


@pytest.mark.parametrize("value", ["maybe", "Yess", "2", 2, 0.5, "done", "-"])
def test_anything_else_is_refused_never_guessed_as_yes(value):
    with pytest.raises(ValueError, match="is not Yes or No"):
        parse_reviewed(value)


# --- import: stored, warned, trimmed, optional ---------------------------------------------------------


def _import(tmp_path, rows, headers=WITH_COLUMNS, settings=None, name="plan.xlsx"):  # noqa: ANN001, ANN202
    settings = settings or fu_settings().model_copy(update={"database_url": f"sqlite:///{tmp_path / 'db.sqlite'}"})
    plan = write_plan(tmp_path / name, rows, headers=headers)
    engine = make_engine(settings.database_url)
    init_db(engine)
    report = run_import(engine, make_plan_source(settings, plan), settings, FixedClock(at(8, 30)), actor="test")
    return engine, report, plan, settings


def _stored(engine) -> dict[str, tuple[str, str | None]]:  # noqa: ANN001
    with Session(engine) as s:
        return {t.task_id: (t.review_status, t.category) for t in s.scalars(select(Task))}


def test_values_are_stored_and_a_bad_value_warns_and_means_no(tmp_path):
    engine, report, _, _ = _import(tmp_path, [
        row("A", "Open client", Reviewed="Yes", Category="  Finance close "),
        row("B", "Load data", Reviewed="n", Category=""),
        row("C", "Post payments", Reviewed="maybe", Category="Data"),
        row("D", "Reconcile"),
    ])
    assert report.ok
    assert _stored(engine) == {"A": ("Yes", "Finance close"), "B": ("No", None), "C": ("No", "Data"),
                               "D": ("No", None)}
    [w] = [w for w in report.warnings if w.code == "bad_reviewed"]
    assert w.task_id == "C" and "'maybe'" in w.message and "treated as No" in w.message
    engine.dispose()


def test_header_names_come_from_settings(tmp_path):
    base = fu_settings().model_copy(update={"database_url": f"sqlite:///{tmp_path / 'db.sqlite'}",
                                            "plan_reviewed_column": "Checked", "plan_category_column": "Bucket"})
    engine, report, _, _ = _import(tmp_path, [row("A", "Open client", Checked="Y", Bucket="Go-live")],
                                   headers=BASE_HEADERS + NEW_HEADERS + ["Checked", "Bucket"], settings=base)
    assert report.ok and _stored(engine) == {"A": ("Yes", "Go-live")}
    engine.dispose()


def test_a_plan_without_the_columns_gets_no_new_note_or_warning(tmp_path):
    engine, report, _, _ = _import(tmp_path, [row("A", "Open client")], headers=BASE_HEADERS + NEW_HEADERS)
    assert report.ok and _stored(engine) == {"A": ("No", None)}
    text = json.dumps(report.to_dict(), default=str)  # the whole report, notes and warnings included
    assert "Reviewed" not in text and "Category" not in text and "bad_reviewed" not in text
    engine.dispose()


def test_reimport_with_changed_review_is_audited_and_releases_the_task(tmp_path):
    engine, _, plan, settings = _import(tmp_path, [row("A", "Open client", Reviewed="No")])
    clock = FixedClock(at(8, 30))
    notify_ready(engine, MockMailProvider(engine, clock), settings, clock)
    with Session(engine) as s:
        assert s.query(Notification).count() == 0  # Reviewed No: held by the review gate
    write_plan(plan, [row("A", "Open client", Reviewed="Yes", Category="Finance")], headers=WITH_COLUMNS)
    run_import(engine, make_plan_source(settings, plan), settings, clock, actor="test")
    with Session(engine) as s:
        [ev] = s.scalars(select(Event).where(Event.event_type == "task_plan_updated")).all()
        assert ev.entity_id == "A" and '"review_status": "No"' in ev.before_json
        assert '"review_status": "Yes"' in ev.after_json and '"category": "Finance"' in ev.after_json
        assert s.get(Task, "A").status == "Not Started"  # the re-import never changes a status
    notify_ready(engine, MockMailProvider(engine, clock), settings, clock)
    with Session(engine) as s:
        assert s.query(Notification).count() == 1 and s.get(Task, "A").status == "Ready - Notified"
    engine.dispose()


# --- Category never, Reviewed only through the review gate (current cycle) ------------------------------


def _world(tmp_path, name: str, review: str | None, **settings_kw) -> dict:
    """Import, email, let the follow-up ladder run, forecast: everything the rules decide, as plain values."""
    rows = [row("A", "Open client", T1), row("B", "Load data", T2, preds="A"),
            row("C", "Post payments", T1, **{"Backup Email": T2}),
            row("D", "Unassigned", None), row("E", "Late start", T2, **{"Start Date": datetime(2026, 12, 6)})]
    if review is not None:
        for i, r in enumerate(rows):
            r.update(Reviewed=review, Category=["Finance", "", "Data", "  Go-live ", None][i])
    d = tmp_path / name
    d.mkdir()
    settings = fu_settings().model_copy(update={"database_url": f"sqlite:///{d / 'db.sqlite'}",
                                                "cutover_manager_email": MGR, **settings_kw})
    plan = write_plan(d / "plan.xlsx", rows, headers=WITH_COLUMNS if review is not None else None)
    engine = make_engine(settings.database_url)
    init_db(engine)
    clock = FixedClock(at(8, 30))
    run_import(engine, make_plan_source(settings, plan), settings, clock, actor="test")
    mail = MockMailProvider(engine, clock)
    notify_ready(engine, mail, settings, clock)
    for h in (10, 11, 12, 13, 15):  # overdue: reminders, backup, escalations
        clock.dt = at(h)
        process_followups(engine, mail, settings, clock)
        notify_ready(engine, mail, settings, clock)
    with Session(engine) as s:
        cid = current_cycle_id(s)
        notes = sorted((n.task_id, n.kind, n.recipient, n.sequence, n.state)
                       for n in s.scalars(select(Notification).where(Notification.cycle_id == cid)))
        steps = sorted((f.task_id, f.episode, f.step, f.number, f.recipient, f.outcome, f.due_sim_utc)
                       for f in s.scalars(select(Followup).where(Followup.cycle_id == cid)))
        statuses = {t.task_id: t.status for t in s.scalars(select(Task))}
        snap = snapshot(s, Principal(Role.LEADERSHIP), clock.now(), settings)
    fv = snap.forecast
    out = {
        "groups": {r.task_id: r.group for r in snap.rows},
        "rows": {r.task_id: (r.overdue, r.minutes_late, r.planned_end, r.forecast_end, r.slip_min, r.at_risk,
                             r.on_critical_path, r.cannot_forecast, r.ladder_stage, r.next_followup)
                 for r in snap.rows},
        "forecast": (fv.available, fv.planned_end, fv.forecast_end, fv.slip_min, fv.lower_bound,
                     tuple(p.task_id for p in fv.critical_path), fv.cannot_forecast_total),
        "notifications": notes, "followups": steps, "statuses": statuses,
        "info": {r.task_id: (r.reviewed, r.plan_category) for r in snap.rows},
    }
    engine.dispose()
    return out


@pytest.mark.parametrize("review,gate", [("Yes", True), ("No", False), ("Yes", False)])
def test_category_never_and_reviewed_only_through_the_gate(tmp_path, review, gate):
    """Category: no effect, ever. Reviewed Yes (gate on), or any Reviewed with the gate off: identical to the
    plan without the columns, so nothing but the gate reads Reviewed."""
    without = _world(tmp_path, "without", None, release_gate_reviewed=gate)
    with_cols = _world(tmp_path, "with", review, release_gate_reviewed=gate)
    assert without["notifications"] and without["followups"]  # the comparison has something to compare
    for key in ("groups", "rows", "forecast", "notifications", "followups", "statuses"):
        assert with_cols[key] == without[key], key
    assert with_cols["info"]["A"] == (review == "Yes", "Finance")
    assert with_cols["info"]["D"] == (review == "Yes", "Go-live")
    assert set(without["info"].values()) == {(False, None)}


def test_reviewed_no_with_the_gate_on_holds_every_task(tmp_path):
    held = _world(tmp_path, "held", "No")
    assert held["notifications"] == [] and held["followups"] == []
    assert set(held["groups"].values()) == {"waiting"}


def test_only_release_gates_reads_reviewed():
    """Source check: the rule modules never touch review_status / reviewed; in task_repo only release_gates()
    does. (Display code - queries, chat, stream_progress, ui - may show it; it decides nothing there.)"""
    import inspect

    from cutover.engine import (categories, followups, forecast, handlers, notifier, overdue_chat, readiness,
                                summary, task_repo, whatif)

    for mod in (categories, followups, forecast, handlers, notifier, overdue_chat, readiness, summary, whatif):
        assert "review_status" not in inspect.getsource(mod), mod.__name__
    src = inspect.getsource(task_repo)
    gate_src = inspect.getsource(task_repo.release_gates)
    assert src.count("review_status") == gate_src.count("review_status") == 1


# --- Test lab: reload / upload reports; earlier cycles untouched ---------------------------------------


def _lab(tmp_path):  # noqa: ANN202
    # Reviewed Yes: these tests are about reload reports and cycles, so the review gate must let them be emailed
    engine, _, plan, settings = _import(tmp_path, [row("A", "Open client", Reviewed="Yes"),
                                                   row("B", "Load data", T2, Reviewed="Yes")])
    settings = settings.model_copy(update={"plan_path": str(plan)})
    return engine, settings, plan


def _reload(engine, settings, *, statuses="keep", payload=None, name=None):  # noqa: ANN001, ANN202
    clock = FixedClock(at(9))
    params = {"confirm": "RELOAD", "source": "upload" if payload else "current", "statuses": statuses}
    cr.enqueue(engine, kind=cr.RELOAD_PLAN, params=params, requested_by="ui:Cutover Manager", clock=clock,
               payload=payload, payload_name=name)
    cr.run_pending(engine, settings, clock, HANDLERS)
    return cr.request_views(engine)[0]


def test_reload_report_shows_the_new_warning(tmp_path):
    engine, settings, plan = _lab(tmp_path)
    write_plan(plan, [row("A", "Open client", Reviewed="perhaps"), row("B", "Load data", T2, Reviewed="Y")],
               headers=WITH_COLUMNS)
    view = _reload(engine, settings)
    assert view.state == "done", view
    with Session(engine) as s:
        report = latest_import(s).report_json
        assert '"bad_reviewed"' in report and "'perhaps'" in report
    assert _stored(engine) == {"A": ("No", None), "B": ("Yes", None)}
    engine.dispose()


def test_upload_validation_report_shows_the_new_warning(tmp_path):
    data = write_plan(tmp_path / "up.xlsx", [row("A", "Open client", Reviewed="??")], headers=WITH_COLUMNS).read_bytes()
    report = validate_upload("up.xlsx", data, fu_settings())
    assert report.ok and [w.task_id for w in report.warnings if w.code == "bad_reviewed"] == ["A"]


def test_reset_reload_leaves_earlier_cycles_untouched(tmp_path):
    engine, settings, plan = _lab(tmp_path)
    clock = FixedClock(at(8, 30))
    notify_ready(engine, MockMailProvider(engine, clock), settings, clock)
    with Session(engine) as s:
        first = current_cycle_id(s)
        before = sorted((n.id, n.task_id, n.kind, n.recipient, n.state, n.cycle_id)
                        for n in s.scalars(select(Notification).where(Notification.cycle_id == first)))
    assert before
    write_plan(plan, [row("A", "Open client", Reviewed="Yes", Category="Finance"), row("B", "Load data", T2)],
               headers=WITH_COLUMNS)
    view = _reload(engine, settings, statuses="reset")
    assert view.state == "done", view
    with Session(engine) as s:
        assert current_cycle_id(s) != first
        after = sorted((n.id, n.task_id, n.kind, n.recipient, n.state, n.cycle_id)
                       for n in s.scalars(select(Notification).where(Notification.cycle_id == first)))
    assert after == before  # the earlier cycle's records are kept exactly
    assert _stored(engine)["A"] == ("Yes", "Finance")
    engine.dispose()


def test_excel_source_default_headers_read_the_columns(tmp_path):
    """Tests and tools that build ExcelPlanSource(path) directly read the default header names too."""
    plan = write_plan(tmp_path / "p.xlsx", [row("A", "Open client", Reviewed="Y", Category="Finance")],
                      headers=WITH_COLUMNS)
    values = ExcelPlanSource(plan).load_tasks().rows[0].values
    assert values["reviewed"] == "Y" and values["category"] == "Finance"
