"""Excel adapter tests: the real sample fixture plus small generated workbooks."""

import hashlib
from datetime import datetime, time
from zoneinfo import ZoneInfo

import openpyxl
import pytest

from cutover.adapters.plan_excel import ExcelPlanSource
from cutover.engine.plan_import import build_plan
from plan_helpers import BASE_HEADERS, SAMPLE_PLAN, write_plan

IST = ZoneInfo("Asia/Kolkata")


def _sha(path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture(scope="module")
def sample_result():
    before = _sha(SAMPLE_PLAN)
    data = ExcelPlanSource(SAMPLE_PLAN).load_tasks()
    result = build_plan(data, tz=IST, day_hours=24, strict=False)
    assert _sha(SAMPLE_PLAN) == before, "sample fixture must never be modified"
    return result


# --- the sample plan (facts from CLAUDE.md) -----------------------------------


def test_sample_counts(sample_result):
    c = sample_result.report.counts
    assert c["tasks"] == 65
    assert c["headers"] == 8
    assert c["invalid"] == 1
    assert c["continuation_rows"] == 4
    assert c["quarantined"] == 0
    assert sample_result.report.ok


def test_sample_task_ids_unique(sample_result):
    ids = [t.task_id for t in sample_result.tasks]
    assert len(ids) == len(set(ids)) == 65


def test_sample_invalid_row_is_row_63(sample_result):
    errs = [e for e in sample_result.report.errors if e.code == "missing_task_id"]
    assert len(errs) == 1
    assert errs[0].row_no == 63 and errs[0].sheet_row == 68
    assert "ZSUPPLANTPARTN" in errs[0].message


def test_sample_headers_and_sections(sample_result):
    t = {x.task_id: x for x in sample_result.tasks}
    assert t["TS-PM-001"].section is None
    assert t["TS-ABAP-003"].section == "02- Cross ERP"
    assert t["TS-LEG-001"].section == "PRP- PNE Legacy Business Tasks"
    assert t["TS-NEO-F-004"].section == "PNE- PRP Neo S4 BusinessTasks"
    assert t["TS-Basis-002"].section == "PRP- PNE Legacy Tasks"
    assert t["TS-Basis-007"].section == "PNE- PRP Neo S4 Tasks"
    stray = [w for w in sample_result.report.warnings if w.code == "header_stray_duration"]
    assert [w.row_no for w in stray] == [7]


def test_sample_durations(sample_result):
    t = {x.task_id: x for x in sample_result.tasks}
    assert t["TS-PM-001"].duration_minutes == 11 * 1440
    assert t["TS-PM-002"].duration_minutes == 2 * 1440
    assert t["TS-ABAP-001"].duration_minutes == 2160
    assert t["TS-ABAP-002"].duration_minutes == 30


def test_sample_dependencies(sample_result):
    deps = set(sample_result.deps)
    assert ("TS-ABAP-003", "TS-Basis-001") in deps
    assert ("TS-ABAP-003", "TS-ABAP-002") in deps
    assert ("TS-LEG-024", "TS-Basis-004") in deps
    assert sample_result.report.counts["dependencies"] == len(deps) == 54


def test_sample_merged_pairs_give_extra_teams(sample_result):
    t = {x.task_id: x for x in sample_result.tasks}
    assert t["TS-LEG-003"].extra_teams == ["Finance"]
    assert t["TS-LEG-009"].extra_teams == ["GES"]
    assert t["TS-NEO-F-005"].extra_teams == ["Finance"]
    assert t["TS-NEO-F-009"].extra_teams == ["GES"]
    merged = {w.task_id for w in sample_result.report.warnings if w.code == "merged_cells"}
    assert merged == {"TS-LEG-003", "TS-LEG-009", "TS-NEO-F-005", "TS-NEO-F-009"}


def test_sample_warnings(sample_result):
    w = sample_result.report.warnings
    blank = {x.task_id for x in w if x.code == "blank_status"}
    assert "TS-LOG-002" in blank and "TS-LEG-013" in blank
    assert {x.task_id for x in sample_result.tasks if x.task_id in blank} == blank
    assert all(x.status == "Not Started" for x in sample_result.tasks if x.task_id in blank)
    assert len([x for x in w if x.code == "missing_assignee"]) == 65
    assert len([x for x in w if x.code == "missing_planned_start"]) == 65
    dup_names = [x for x in w if x.code == "duplicate_task_name"]
    assert len(dup_names) == 6
    notes = " ".join(x.message for x in w if x.code == "source_note")
    assert "People" in notes and "SupportTeams" in notes and "Primary Email" in notes


# --- generated workbooks ------------------------------------------------------


def test_reads_new_columns_people_and_support_teams(tmp_path):
    path = write_plan(
        tmp_path / "p.xlsx",
        [
            {"Task ID": "T1", "Task Name": "One", "System Details": "S4", "Cutover Phase": "Tech",
             "Assigned To": "Asha", "Start Date": datetime(2026, 12, 5), "Start Time": time(9, 0),
             "Duration": "2h", "Status": "Not Started", "Critical (Y/N)": "Y",
             "Support Team Email": "basis@example.com"},
            {"Task ID": "T2", "Task Name": "Two", "System Details": "S4", "Cutover Phase": "Tech",
             "Predecessors": "T1", "Primary Email": "ravi@example.com", "Duration": "1d"},
        ],
        people=[{"email": "asha@example.com", "name": "Asha", "manager_email": "m@example.com", "level": "L2",
                 "role": "Workstream Lead", "stream": "Basis"}],
        support_teams=[{"key": "basis", "email": "basis@example.com"}],
    )
    data = ExcelPlanSource(path).load_tasks()
    assert data.notes == []
    r = build_plan(data, tz=IST, day_hours=24, strict=False)
    t = {x.task_id: x for x in r.tasks}
    assert t["T1"].critical and t["T1"].primary_email == "asha@example.com"
    assert t["T1"].support_team_email == "basis@example.com"
    assert t["T1"].planned_end == datetime(2026, 12, 5, 11, 0, tzinfo=IST)
    assert t["T2"].primary_email == "ravi@example.com"
    assert r.deps == [("T2", "T1")]
    assert (r.people[0].role, r.people[0].stream) == ("Workstream Lead", "Basis")
    assert r.support_teams[0].key == "basis"


def test_header_row_found_below_title_and_columns_in_any_order(tmp_path):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Cutover plan v3"])
    ws.append([])
    ws.append(["task id", "Predecessors", "TASK NAME", "Cutover Phase", "System Details"])
    ws.append(["T1", None, "One", "Tech", "S4"])
    wb.save(tmp_path / "p.xlsx")
    data = ExcelPlanSource(tmp_path / "p.xlsx").load_tasks()
    assert data.missing_required == []
    assert data.rows[0].sheet_row == 4 and data.rows[0].get("task_name") == "One"


def test_missing_required_column_reported(tmp_path):
    headers = [h for h in BASE_HEADERS if h != "Predecessors"]
    path = write_plan(tmp_path / "p.xlsx", [{"Task ID": "T1", "Task Name": "One"}], headers=headers)
    data = ExcelPlanSource(path).load_tasks()
    assert data.missing_required == ["Predecessors"]


def test_no_task_sheet_is_fatal(tmp_path):
    wb = openpyxl.Workbook()
    wb.active.append(["nothing", "here"])
    wb.save(tmp_path / "p.xlsx")
    data = ExcelPlanSource(tmp_path / "p.xlsx").load_tasks()
    assert data.missing_required  # cannot import anything
    assert not build_plan(data, tz=IST, day_hours=24, strict=False).report.ok


def test_merged_rows_flagged(tmp_path):
    path = write_plan(
        tmp_path / "p.xlsx",
        [
            {"Task ID": "T1", "Task Name": "One", "System Details": "S4", "Cutover Phase": "Tech", "Team": "A"},
            {"Team": "B"},
        ],
        merges=["B2:B3", "C2:C3"],
    )
    rows = ExcelPlanSource(path).load_tasks().rows
    assert rows[0].merged and not rows[0].merge_continuation
    assert rows[1].merged and rows[1].merge_continuation


# --- update_task --------------------------------------------------------------


def test_update_task_writes_back(sample_copy):
    src = ExcelPlanSource(sample_copy)
    src.update_task("TS-LEG-003", {"status": "In Progress", "percent_complete": 50, "comments": "started"})
    ws = openpyxl.load_workbook(sample_copy).active
    row = next(r for r in ws.iter_rows(min_row=2, values_only=True) if r[1] == "TS-LEG-003")
    assert row[14] == "In Progress" and row[15] == 50 and row[16] == "started"
    # merged cells survive the save
    assert "B18:B19" in {str(m) for m in ws.merged_cells.ranges}
    # still parses to the same plan
    r = build_plan(ExcelPlanSource(sample_copy).load_tasks(), tz=IST, day_hours=24, strict=False)
    assert r.report.counts["tasks"] == 65


def test_update_task_rejects_unknown_task_and_field(sample_copy):
    src = ExcelPlanSource(sample_copy)
    with pytest.raises(KeyError):
        src.update_task("NOPE", {"status": "Completed"})
    with pytest.raises(ValueError):
        src.update_task("TS-LEG-003", {"task_name": "hacked"})
