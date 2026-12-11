"""v0.28 production schedule shift - the write paths (local file + SharePoint mock; no network).

Proves: only the four date/time cells of Task-ID rows ever change; the status write-back can never write a date;
the database matches the plan after success (and the plan watcher does not re-import or flag it as external);
nothing changes on failure; a read-back mismatch raises the blocking alarm; the upload guards refuse plans whose
features openpyxl would drop or alter."""

from __future__ import annotations

import io
import json
import zipfile
from datetime import datetime, timedelta

import openpyxl
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from cutover.adapters.graph_client import GraphError
from cutover.adapters.plan_excel import schedule_guard, upload_unsafe_parts, workbook_features
from cutover.db import Event, Task
from cutover.engine import control_requests as cr
from cutover.engine import plan_writeback as wb
from cutover.engine import schedule_shift as ss
from cutover.engine.cutover_start import SOURCE_SHIFT, effective_cutover_start
from cutover.engine.plan_watch import check_plan_file, check_plan_source
from cutover.engine.test_lab import HANDLERS
from graph_fakes import sample_bytes
from plan_helpers import FixedClock
from sharepoint_helpers import make_sp_env
from test_followup_runner import IST, at
from test_graph_client import assert_no_secret_in_db
from test_schedule_shift import CM, FUTURE, make_env, request

pytestmark = pytest.mark.usefixtures("no_network")
DATE_COLS = {9, 10, 11, 12}  # Start Date, Start Time, End Date, End Time in the sample layout
HOUR = 60


def dated(data: bytes, n: int = 6) -> bytes:
    """A copy of the sample plan with dates on its first n Task-ID rows (the sample itself has blank dates)."""
    book = openpyxl.load_workbook(io.BytesIO(data))
    ws = book.worksheets[0]
    done = 0
    for r in range(2, ws.max_row + 1):
        if ws.cell(row=r, column=2).value and done < n:
            ws.cell(row=r, column=9).value = datetime(2026, 12, 5)
            ws.cell(row=r, column=10).value = f"{8 + done:02d}:00"
            ws.cell(row=r, column=11).value = datetime(2026, 12, 5)
            ws.cell(row=r, column=12).value = f"{9 + done:02d}:00"
            done += 1
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def changed_cells(a: bytes, b: bytes) -> set[tuple[str, int, int]]:
    def values(data):  # noqa: ANN001, ANN202
        book = openpyxl.load_workbook(io.BytesIO(data))
        return {(ws.title, c.row, c.column): c.value for ws in book.worksheets for row in ws.iter_rows() for c in row
                if c.value is not None}
    va, vb = values(a), values(b)
    return {k for k in set(va) | set(vb) if va.get(k) != vb.get(k)}


def with_part(data: bytes, name: str) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as src, zipfile.ZipFile(out, "w") as dst:
        for item in src.infolist():
            dst.writestr(item, src.read(item.filename))
        dst.writestr(name, b"\x89PNG")
    return out.getvalue()


def shifted_events(engine) -> list[Event]:  # noqa: ANN001
    with Session(engine) as s:
        return list(s.scalars(select(Event).where(Event.event_type == ss.EVENT_SHIFTED)))


def planned(engine) -> dict:  # noqa: ANN001
    with Session(engine) as s:
        return {t.task_id: (t.planned_start_utc, t.planned_end_utc) for t in s.scalars(select(Task))}


def run(engine, settings, clock):  # noqa: ANN001, ANN201
    cr.run_pending(engine, settings, clock, HANDLERS)
    return cr.request_views(engine)[0]


# --- the guards (pure) -----------------------------------------------------------------------------------------


def test_the_guard_accepts_a_pure_shift_and_refuses_anything_else():
    from cutover.adapters.plan_excel import shift_workbook_bytes

    original = dated(sample_bytes())
    shifted, outcome = shift_workbook_bytes(original, timedelta(hours=2), IST)
    assert outcome.moves and schedule_guard(original, shifted) == []
    assert {c for _, _, c in changed_cells(original, shifted)} <= DATE_COLS

    book = openpyxl.load_workbook(io.BytesIO(shifted))
    book.worksheets[0].cell(row=3, column=15).value = "Complete"  # a Status cell
    out = io.BytesIO()
    book.save(out)
    assert any("outside the four" in p for p in schedule_guard(original, out.getvalue()))

    book = openpyxl.load_workbook(io.BytesIO(shifted))
    book.worksheets[0].merged_cells.ranges = set()  # a workbook feature changes
    out = io.BytesIO()
    book.save(out)
    assert any("merged ranges" in p for p in schedule_guard(original, out.getvalue()))
    assert workbook_features(original)["merged ranges"] > 0


def test_the_guard_counts_validations_formats_names_protection_and_hidden_sheets():
    from openpyxl.formatting.rule import CellIsRule
    from openpyxl.workbook.defined_name import DefinedName
    from openpyxl.worksheet.datavalidation import DataValidation

    original = dated(sample_bytes())
    book = openpyxl.load_workbook(io.BytesIO(original))
    ws = book.worksheets[0]
    dv = DataValidation(type="list", formula1='"A,B"')
    ws.add_data_validation(dv)
    dv.add("Q2")
    ws.conditional_formatting.add("O2:O9", CellIsRule(operator="equal", formula=['"x"']))
    book.defined_names["plan_range"] = DefinedName("plan_range", attr_text="Sheet1!$A$1:$B$2")
    ws.protection.sheet = True
    book.create_sheet("hidden").sheet_state = "hidden"
    out = io.BytesIO()
    book.save(out)
    counts = workbook_features(out.getvalue())
    assert all(counts[k] >= 1 for k in ("data validations", "conditional formats", "defined names",
                                        "sheet protection", "hidden sheets")), counts


def test_parts_an_upload_would_drop_are_detected():
    base = sample_bytes()
    assert upload_unsafe_parts(base) == []
    assert upload_unsafe_parts(with_part(base, "xl/media/image1.png")) == ["images"]
    assert upload_unsafe_parts(with_part(base, "xl/charts/chart1.xml")) == ["charts"]
    assert upload_unsafe_parts(with_part(base, "xl/pivotTables/p1.xml")) == ["pivot tables"]
    assert upload_unsafe_parts(with_part(base, "xl/drawings/d1.xml")) == ["drawings"]


def test_the_status_write_back_can_never_write_a_date():
    for writer in (wb.RangeWriter(), wb.UploadWriter()):
        change = wb.Change("TS-PM-001", "start_date", "Sheet1", "I2", "2026-12-06")
        with pytest.raises(wb.ScheduleGuardError, match="start_date"):
            writer.write(None, b"", [change], '"etag"')  # refused before the fetcher is touched
    assert set(wb.KEYS) == {"status", "percent_complete", "comments"}


def test_write_schedule_refuses_before_sending_anything():
    original = dated(sample_bytes())
    calls = []

    class Fetcher:
        def write(self, fn):  # noqa: ANN001, ANN202
            calls.append(fn)

    with pytest.raises(wb.ScheduleGuardError, match="images"):
        wb.PlanCellWriter().write_schedule(Fetcher(), with_part(original, "xl/media/i.png"), original, '"e"')
    book = openpyxl.load_workbook(io.BytesIO(original))
    book.worksheets[0].cell(row=2, column=17).value = "note"  # a Comments cell
    out = io.BytesIO()
    book.save(out)
    with pytest.raises(wb.ScheduleGuardError, match="outside"):
        wb.PlanCellWriter().write_schedule(Fetcher(), original, out.getvalue(), '"e"')
    assert calls == []


# --- local file --------------------------------------------------------------------------------------------------


def test_local_shift_writes_only_the_date_cells_and_the_database_follows(tmp_path):
    env = make_env(tmp_path)
    engine, settings, clock, plan = env
    raw = plan.read_bytes()
    before = planned(engine)
    request(env, ss.preview_schedule_shift(Session(engine), CM, settings, clock, shift_minutes=26 * HOUR))
    view = run(engine, settings, clock)
    assert view.state == "done", view.result
    new = plan.read_bytes()
    assert changed_cells(raw, new) and {c for _, _, c in changed_cells(raw, new)} <= DATE_COLS
    after = planned(engine)
    for tid, (start, end) in before.items():
        if start is not None:
            assert after[tid][0] - start == timedelta(hours=26)
        if end is not None:
            assert after[tid][1] - end == timedelta(hours=26)
    with Session(engine) as s:
        assert effective_cutover_start(s, settings) == (at(10, day=6), SOURCE_SHIFT)
    ev = shifted_events(engine)[0]
    data = json.loads(ev.after_json)
    assert data["write_mode"] == "local file" and data["tasks_shifted"] == 2 and data["date_cells"] == 4
    assert data["sha256_before"] != data["sha256_after"] and ev.actor == "ui:Cutover Manager"
    assert (tmp_path / "backups").is_dir() and any((tmp_path / "backups").glob("schedule-*-plan.xlsx"))
    assert check_plan_file(engine, settings, clock, plan, now_real=FUTURE) is None  # own write: not re-imported
    with Session(engine) as s:
        assert not s.scalars(select(Event).where(Event.event_type == "plan_changed_externally")).all()


def test_local_failure_restores_the_plan_and_changes_nothing(tmp_path, monkeypatch):
    env = make_env(tmp_path)
    engine, settings, clock, plan = env
    raw, before = plan.read_bytes(), planned(engine)
    request(env, ss.preview_schedule_shift(Session(engine), CM, settings, clock, shift_minutes=HOUR))
    monkeypatch.setattr(ss, "_verified", lambda *a: ["the dates read back differ from the dates written"])
    view = run(engine, settings, clock)
    assert view.state == "failed" and "restored" in view.result["error"]
    assert plan.read_bytes() == raw and planned(engine) == before and shifted_events(engine) == []
    with Session(engine) as s:
        assert effective_cutover_start(s, settings)[0] == at(8)


def test_local_plan_with_an_image_is_refused(tmp_path):
    env = make_env(tmp_path)
    engine, settings, clock, plan = env
    plan.write_bytes(with_part(plan.read_bytes(), "xl/media/logo.png"))
    assert check_plan_file(engine, settings, clock, plan, now_real=FUTURE) == "imported"
    pv = ss.preview_schedule_shift(Session(engine), CM, settings, clock, shift_minutes=HOUR)
    assert not pv.possible and any("images" in r for r in pv.refusals)


# --- SharePoint (mock) ----------------------------------------------------------------------------------------


CLOCK = FixedClock(at(6, day=4))


@pytest.fixture
def sp(tmp_path, monkeypatch):
    e = make_sp_env(tmp_path, monkeypatch, content=dated(sample_bytes()), cutover_start="2026-12-05T08:00")
    assert check_plan_source(e.engine, e.settings, CLOCK, now_real=1000.0) == "imported"
    return e


def sp_request(e, minutes=2 * HOUR):  # noqa: ANN001, ANN201
    with Session(e.engine) as s:
        pv = ss.preview_schedule_shift(s, e.cm, e.settings, CLOCK, shift_minutes=minutes)
    assert pv.source_type == "sharepoint"
    if pv.possible:
        ss.request_schedule_shift(e.engine, e.cm, e.settings, CLOCK, preview=pv, reason="moved",
                                  confirm=ss.SHIFT_CONFIRM)
    return pv


def enable(e) -> None:  # noqa: ANN001
    with Session(e.engine) as s, s.begin():
        wb.set_writeback(s, e.cm, e.base, True, confirm=wb.ENABLE_WORD)


def test_sharepoint_with_dates_and_write_back_off_is_refused(sp):
    pv = sp_request(sp)
    assert not pv.possible and any("write-back is off" in r for r in pv.reasons)
    assert sp.fake.graph_calls("PUT") == []


def test_sharepoint_shift_uploads_once_verifies_and_imports_intentionally(sp):
    enable(sp)
    original, before = sp.fake.content, planned(sp.engine)
    reloads = len(sp.events("plan_reloaded"))
    sp_request(sp)
    view = run(sp.engine, sp.settings, CLOCK)
    assert view.state == "done", view.result
    assert len(sp.fake.graph_calls("PUT")) == 1 and sp.fake.graph_calls("PATCH") == []
    assert {c for _, _, c in changed_cells(original, sp.fake.content)} <= DATE_COLS
    after = planned(sp.engine)
    assert any(v[0] for v in before.values())
    for tid, (start, _) in before.items():
        if start is not None:
            assert after[tid][0] - start == timedelta(hours=2)
    data = json.loads(shifted_events(sp.engine)[0].after_json)
    assert data["write_mode"] == "sharepoint upload" and data["etag_before"] != data["etag_after"]
    assert data["etag_after"] == sp.fake.etag()
    assert check_plan_source(sp.engine, sp.settings, CLOCK, now_real=2000.0) is None  # never re-imported
    assert sp.events("plan_changed_externally") == [] and len(sp.events("plan_reloaded")) == reloads
    with Session(sp.engine) as s:
        assert wb.external_change(s) is None
        assert not ss.schedule_lock(s, sp.settings, CLOCK).locked  # the source + import state stay ok
    assert_no_secret_in_db(sp.engine)


def test_one_conflict_on_the_same_bytes_is_retried_once(sp, monkeypatch):
    enable(sp)
    sp_request(sp)
    real, seen = sp.fake._write, []

    def write(if_match, apply):  # noqa: ANN001, ANN202
        seen.append(if_match)
        if len(seen) == 1:  # SharePoint re-tagged the file (same bytes): the first PUT gets 412
            sp.fake.writes += 1
        return real(if_match, apply)

    monkeypatch.setattr(sp.fake, "_write", write)
    assert run(sp.engine, sp.settings, CLOCK).state == "done"
    assert len(sp.fake.graph_calls("PUT")) == 2


def test_a_conflict_with_a_changed_file_is_refused_and_nothing_changes(sp):
    enable(sp)
    before = planned(sp.engine)
    sp_request(sp)
    edited = dated(sample_bytes(), n=3)
    sp.fake.edit_before_write = edited
    view = run(sp.engine, sp.settings, CLOCK)
    assert view.state == "failed" and "someone else" in view.result["error"]
    assert sp.fake.content == edited and planned(sp.engine) == before and shifted_events(sp.engine) == []
    with Session(sp.engine) as s:
        assert ss.alarm(s) is None and effective_cutover_start(s, sp.settings)[0] == at(8)


def test_a_locked_or_forbidden_upload_changes_nothing(sp):
    enable(sp)
    before, content = planned(sp.engine), sp.fake.content
    sp_request(sp)
    sp.fake.locked = True
    view = run(sp.engine, sp.settings, CLOCK)
    assert view.state == "failed" and "nothing changed" in view.result["error"]
    assert sp.fake.content == content and planned(sp.engine) == before


def test_a_read_back_mismatch_raises_the_blocking_alarm(sp, monkeypatch):
    enable(sp)
    before = planned(sp.engine)
    sp_request(sp)
    real = sp.fake._write
    tampered = dated(sample_bytes(), n=2)

    def write(if_match, apply):  # noqa: ANN001, ANN202
        return real(if_match, lambda: setattr(sp.fake, "content", tampered))

    monkeypatch.setattr(sp.fake, "_write", write)
    view = run(sp.engine, sp.settings, CLOCK)
    assert view.state == "failed" and "ALARM" in view.result["error"]
    assert planned(sp.engine) == before and shifted_events(sp.engine) == []
    assert len(sp.events("schedule_shift_alarm")) == 1
    with Session(sp.engine) as s:
        assert any("alarm" in r for r in ss.schedule_lock(s, sp.settings, CLOCK).reasons)
    assert_no_secret_in_db(sp.engine)


def test_a_lost_answer_is_read_back_and_verified(sp, monkeypatch):
    enable(sp)
    sp_request(sp)
    real = wb.PlanCellWriter.write_schedule

    def lost(self, fetcher, original, shifted, if_match):  # noqa: ANN001, ANN202
        real(self, fetcher, original, shifted, if_match)
        raise GraphError("timeout", "Microsoft not reachable (timeout)")

    monkeypatch.setattr(wb.PlanCellWriter, "write_schedule", lost)
    assert run(sp.engine, sp.settings, CLOCK).state == "done"  # the upload did land: verified and imported


def test_a_lost_answer_with_nothing_written_changes_nothing(sp, monkeypatch):
    enable(sp)
    content = sp.fake.content
    sp_request(sp)

    def lost(self, fetcher, original, shifted, if_match):  # noqa: ANN001, ANN202
        raise GraphError("network", "Microsoft not reachable (network error)")

    monkeypatch.setattr(wb.PlanCellWriter, "write_schedule", lost)
    view = run(sp.engine, sp.settings, CLOCK)
    assert view.state == "failed" and "nothing changed" in view.result["error"] and sp.fake.content == content


def test_sharepoint_plan_with_a_chart_is_refused_and_says_so(tmp_path, monkeypatch):
    e = make_sp_env(tmp_path, monkeypatch, content=with_part(dated(sample_bytes()), "xl/charts/chart1.xml"),
                    cutover_start="2026-12-05T08:00")
    assert check_plan_source(e.engine, e.settings, CLOCK, now_real=1000.0) == "imported"
    enable(e)
    pv = sp_request(e)
    assert not pv.possible and any("charts" in r and "drop" in r for r in pv.reasons)
    assert e.fake.graph_calls("PUT") == []


def test_undated_sharepoint_plan_moves_only_the_start_even_with_write_back_off(tmp_path, monkeypatch):
    e = make_sp_env(tmp_path, monkeypatch, cutover_start="2026-12-05T08:00")  # the sample: blank dates
    assert check_plan_source(e.engine, e.settings, CLOCK, now_real=1000.0) == "imported"
    pv = sp_request(e)
    assert pv.possible and pv.date_cells == 0
    assert run(e.engine, e.settings, CLOCK).state == "done"
    assert e.fake.graph_calls("PUT") == []
    assert json.loads(shifted_events(e.engine)[0].after_json)["date_cells"] == 0
