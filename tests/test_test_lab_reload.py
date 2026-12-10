"""Phase 11 Test lab - Reload plan data: re-import mid-run, optionally from an uploaded .xlsx,
keeping or resetting statuses. Executed by the agent from a control request."""

import io
from datetime import datetime, timedelta

import openpyxl
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from cutover.adapters.plan_excel import ExcelPlanSource
from cutover.db import Task, current_cycle_id, init_db, make_engine
from cutover.engine import control_requests as cr
from cutover.engine.plan_store import run_import
from cutover.engine.plan_watch import check_plan_file
from cutover.engine.task_repo import set_task_status
from cutover.engine.test_lab import HANDLERS, check_upload, validate_upload
from plan_helpers import FixedClock, write_plan
from test_followup_runner import T1, T2, at, settings as fu_settings


def row(task_id, name, email=T1, status="Not Started"):
    return {"Task ID": task_id, "Task Name": name, "Stream": "Basis", "Primary Email": email,
            "Assigned To": "Asha", "Duration": "2h", "Status": status}


def xlsx_bytes(tmp_path, rows, name="upload.xlsx") -> bytes:
    return write_plan(tmp_path / name, rows).read_bytes()


@pytest.fixture
def lab(tmp_path):
    plan = write_plan(tmp_path / "plan.xlsx", [row("A", "Open client"), row("B", "Load data", T2)])
    settings = fu_settings().model_copy(update={"database_url": f"sqlite:///{tmp_path / 'db.sqlite'}",
                                                "plan_path": str(plan)})
    engine = make_engine(settings.database_url)
    init_db(engine)
    clock = FixedClock(at(9))
    run_import(engine, ExcelPlanSource(plan), settings, clock, actor="test")
    with Session(engine) as s, s.begin():  # progress the new plan must not undo (keep)
        set_task_status(s, "A", "Completed", "done", actor="manager", clock=clock, settings=settings)
    yield engine, settings, clock, plan
    engine.dispose()


def request(lab, *, payload=None, name=None, settings=None, **params):
    engine, base, clock, _ = lab
    params.setdefault("confirm", "RELOAD")
    cr.enqueue(engine, kind=cr.RELOAD_PLAN, params=params, requested_by="ui:Cutover Manager", clock=clock,
               payload=payload, payload_name=name)
    cr.run_pending(engine, settings or base, clock, HANDLERS)
    return cr.request_views(engine)[0]


def tasks(engine) -> dict[str, tuple[str, bool]]:
    with Session(engine) as s:
        return {t.task_id: (t.status, t.removed) for t in s.scalars(select(Task))}


def cycle(engine) -> int:
    with Session(engine) as s:
        return current_cycle_id(s)


def excel_statuses(plan) -> dict[str, str]:
    wb = openpyxl.load_workbook(plan)
    ws = wb.active
    h = [c.value for c in ws[1]]
    out = {r[h.index("Task ID")]: r[h.index("Status")] for r in ws.iter_rows(min_row=2, values_only=True)}
    wb.close()
    return out


# --- re-import the current file ---------------------------------------------------------------


def test_keep_reimports_the_current_file_and_keeps_db_statuses(lab):
    engine, settings, clock, plan = lab
    write_plan(plan, [row("A", "Open client"), row("B", "Load data", T2), row("C", "Post payments")])
    view = request(lab, source="current", statuses="keep")
    assert view.state == "done", view.result
    assert view.result["import"]["tasks"] == 3 and "plan_backup" not in view.result
    assert tasks(engine) == {"A": ("Completed", False), "B": ("Not Started", False), "C": ("Not Started", False)}
    assert cycle(engine) == 1
    future = (datetime.now() + timedelta(hours=1)).timestamp()
    assert check_plan_file(engine, settings, clock, path=plan, now_real=future) is None  # no re-import loop


def test_keep_with_the_current_file_is_allowed_with_real_settings(lab):
    real = lab[1].model_copy(update={"mail_provider": "imap_smtp", "dry_run": False})
    assert request(lab, settings=real, source="current", statuses="keep").state == "done"


# --- upload a new plan ------------------------------------------------------------------------------


def test_upload_keep_replaces_the_plan_after_a_backup(lab, tmp_path):
    engine, _, _, plan = lab
    old = plan.read_bytes()
    new = xlsx_bytes(tmp_path, [row("A", "Open client"), row("D", "Reconcile")])
    view = request(lab, payload=new, name="v2.xlsx", source="upload", statuses="keep")
    assert view.state == "done", view.result
    assert plan.read_bytes() == new
    backup = tmp_path / "backups" / view.result["plan_backup"]
    assert view.result["plan_backup"].startswith("reload-") and backup.read_bytes() == old
    assert tasks(engine) == {"A": ("Completed", False), "B": ("Not Started", True), "D": ("Not Started", False)}
    assert cycle(engine) == 1


def test_upload_reset_imports_then_starts_a_new_cycle(lab, tmp_path):
    engine, _, _, plan = lab
    new = xlsx_bytes(tmp_path, [row("A", "Open client"), row("D", "Reconcile")])
    view = request(lab, payload=new, name="v2.xlsx", source="upload", statuses="reset")
    assert view.state == "done", view.result
    assert view.result["reset"]["new_cycle"] == 2 and cycle(engine) == 2
    assert {t: st for t, (st, removed) in tasks(engine).items() if not removed} == \
           {"A": "Not Started", "D": "Not Started"}
    assert excel_statuses(plan) == {"A": "Not Started", "D": "Not Started"}


def test_reset_with_the_current_file(lab):
    engine, _, _, _ = lab
    view = request(lab, source="current", statuses="reset")
    assert view.state == "done" and cycle(engine) == 2 and tasks(engine)["A"] == ("Not Started", False)


# --- refusals: the plan file and the database stay as they were ----------------------------------------


def _unchanged(lab, before_bytes, before_tasks, tmp_path):
    engine, _, _, plan = lab
    assert plan.read_bytes() == before_bytes and tasks(engine) == before_tasks and cycle(engine) == 1
    assert not (tmp_path / "backups").exists()


def test_an_upload_that_fails_validation_is_refused(lab, tmp_path):
    engine, _, _, plan = lab
    before = plan.read_bytes(), tasks(engine)
    wb = openpyxl.Workbook()
    wb.active.append(["Nothing", "useful"])
    buf = io.BytesIO()
    wb.save(buf)
    view = request(lab, payload=buf.getvalue(), name="bad.xlsx", source="upload", statuses="keep")
    assert view.state == "refused" and "failed validation" in view.result["reason"]
    _unchanged(lab, *before, tmp_path)


@pytest.mark.parametrize("name, data, match", [
    ("plan.xlsm", b"PK\x03\x04 macro workbook", ".xlsx files are accepted"),
    ("plan.xlsx", b"%PDF-1.7 not excel", "not an Excel workbook"),
    (None, b"PK\x03\x04", ".xlsx files are accepted"),
])
def test_wrong_files_are_refused(lab, tmp_path, name, data, match):
    engine, _, _, plan = lab
    before = plan.read_bytes(), tasks(engine)
    view = request(lab, payload=data, name=name, source="upload", statuses="keep")
    assert view.state == "refused" and match in view.result["reason"]
    _unchanged(lab, *before, tmp_path)


@pytest.mark.parametrize("update", [{"mail_provider": "imap_smtp"}, {"chat_provider": "teams"}, {"dry_run": False}])
@pytest.mark.parametrize("source, statuses", [("upload", "keep"), ("current", "reset")])
def test_upload_and_reset_are_test_mode_only(lab, tmp_path, update, source, statuses):
    engine, settings, _, plan = lab
    before = plan.read_bytes(), tasks(engine)
    new = xlsx_bytes(tmp_path, [row("Z", "Other")])
    view = request(lab, settings=settings.model_copy(update=update), payload=new if source == "upload" else None,
                   name="v2.xlsx" if source == "upload" else None, source=source, statuses=statuses)
    assert view.state == "refused" and "test-mode only" in view.result["reason"]
    _unchanged(lab, *before, tmp_path)


@pytest.mark.parametrize("params, match", [
    ({"confirm": "yes", "source": "current", "statuses": "keep"}, "confirmation"),
    ({"source": "elsewhere", "statuses": "keep"}, "source must be"),
    ({"source": "current", "statuses": "maybe"}, "statuses must be"),
    ({"source": "upload", "statuses": "keep"}, "no file was uploaded"),
])
def test_bad_parameters_are_refused(lab, tmp_path, params, match):
    engine, _, _, plan = lab
    before = plan.read_bytes(), tasks(engine)
    view = request(lab, **params)
    assert view.state == "refused" and match in view.result["reason"]
    _unchanged(lab, *before, tmp_path)


def test_validated_upload_that_fails_import_restores_the_previous_plan(lab, tmp_path, monkeypatch):
    engine, _, _, plan = lab
    old = plan.read_bytes()
    from cutover.engine import test_lab

    real_import = test_lab.run_import

    def failing(*a, **kw):
        rep = real_import(*a, **{**kw})
        rep.ok, rep.fatal = False, "simulated import failure"
        return rep

    monkeypatch.setattr(test_lab, "run_import", failing)
    view = request(lab, payload=xlsx_bytes(tmp_path, [row("A", "Open client")]), name="v2.xlsx",
                   source="upload", statuses="keep")
    assert view.state == "failed" and "previous plan stays in force" in view.result["error"]
    assert plan.read_bytes() == old


# --- read-only validation for the Test lab preview ------------------------------------------------------


def test_validate_upload_is_read_only(lab, tmp_path):
    engine, settings, _, plan = lab
    before = plan.read_bytes(), tasks(engine)
    report = validate_upload("v2.xlsx", xlsx_bytes(tmp_path, [row("A", "x"), row("D", "y")]), settings)
    assert report.ok and report.counts["tasks"] == 2
    assert plan.read_bytes() == before[0] and tasks(engine) == before[1]
    with pytest.raises(ValueError, match="accepted"):
        validate_upload("v2.xlsm", b"PK\x03\x04", settings)


def test_check_upload_size_cap():
    assert "too large" in check_upload("big.xlsx", b"PK\x03\x04" + b"0" * cr.MAX_PAYLOAD_BYTES)
    assert check_upload("ok.XLSX", b"PK\x03\x04rest") is None
