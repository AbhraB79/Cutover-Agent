"""v0.26 SharePoint write-back with guard rails (mock Graph only): off by default, only three cells, literal
text, conditional on the eTag, 412 -> one re-read, conflicts audited, own writes never re-imported, external
changes imported + audited + warned until acknowledged, Test lab refusals."""

from __future__ import annotations

import io
import json
import logging

import openpyxl
import pytest
from sqlalchemy.orm import Session

from cutover.db import Task
from cutover.engine import client_settings as cs
from cutover.engine import plan_location as pl
from cutover.engine import plan_writeback as wb
from cutover.engine.admin_access import AdminActor
from cutover.engine.cm_access import CutoverManagerAccessError, CutoverManagerActor
from cutover.engine.control_requests import Refused
from cutover.engine.plan_sync import sync_task_to_plan
from cutover.engine.plan_watch import check_plan_source
from graph_fakes import SECRET, TOKEN_PREFIX, sample_bytes
from plan_contract import CLOCK_AT, snapshot
from plan_helpers import FixedClock
from sharepoint_helpers import FILE_URL, make_sp_env
from test_graph_client import assert_no_secret_in_db

pytestmark = pytest.mark.usefixtures("no_network")
CLOCK = FixedClock(CLOCK_AT)
T = "TS-PM-001"


@pytest.fixture
def env(tmp_path, monkeypatch):
    e = make_sp_env(tmp_path, monkeypatch)
    e.now = 1000.0
    assert poll(e) == "imported"
    return e


def poll(e):  # noqa: ANN001, ANN201
    e.now = getattr(e, "now", 1000.0) + 61
    return check_plan_source(e.engine, e.settings, CLOCK, now_real=e.now)


def enable(e, mode: str | None = None) -> None:  # noqa: ANN001
    with Session(e.engine) as s, s.begin():
        wb.set_writeback(s, e.cm, e.base, True, confirm=wb.ENABLE_WORD)
    if mode:
        e.base = e.base.model_copy(update={"plan_writeback_mode": mode})


def set_task(e, tid: str, **fields) -> None:  # noqa: ANN001
    with Session(e.engine) as s, s.begin():
        t = s.get(Task, tid)
        for k, v in fields.items():
            setattr(t, k, v)


def cells(content: bytes) -> dict:
    out = {}
    book = openpyxl.load_workbook(io.BytesIO(content))
    for ws in book.worksheets:
        for row in ws.iter_rows():
            for c in row:
                if c.value is not None:
                    out[(ws.title, c.coordinate)] = (c.value, c.data_type)
    return out


def row_of(content: bytes, tid: str) -> int:
    ws = openpyxl.load_workbook(io.BytesIO(content)).worksheets[0]
    return next(r for r in range(2, ws.max_row + 1) if ws.cell(row=r, column=2).value == tid)


# --- off by default ---------------------------------------------------------------------------------------


def test_writeback_is_off_by_default_and_per_event_writers_write_nothing(env):
    set_task(env, T, status="Completed", percent_complete=100.0)
    assert wb.run_writeback(env.engine, env.settings, CLOCK).state == "disabled"
    assert env.fake.graph_calls("PUT") == [] and env.fake.graph_calls("PATCH") == []
    assert pl.plan_writer(env.settings) is None
    assert sync_task_to_plan(env.engine, pl.plan_writer(env.settings), T, CLOCK, actor="t") is None
    assert env.events("plan_updated") == [] and env.events("plan_update_failed") == []


def test_enabling_needs_the_cutover_manager_and_the_typed_word(env):
    """v0.27 (was ..._needs_the_admin_...): Cutover Manager only; a forged actor AND the verified Admin are refused."""
    with Session(env.engine) as s, s.begin():
        for word in (None, "", "enable writeback", "YES"):
            with pytest.raises(cs.SettingError, match=wb.ENABLE_WORD):
                wb.set_writeback(s, env.cm, env.base, True, confirm=word)
        for bad in (AdminActor(token=""), env.admin, CutoverManagerActor(token="")):
            with pytest.raises(CutoverManagerAccessError):
                wb.set_writeback(s, bad, env.base, True, confirm=wb.ENABLE_WORD)
        assert wb.set_writeback(s, env.cm, env.base, False) is False  # turning off needs no word
    ev = env.events("client_setting_changed")
    assert ev[-1].entity_id == cs.PLAN_WRITEBACK_ENABLED and json.loads(ev[-1].after_json) == {"value": "false"}


def test_never_writes_before_the_first_import(tmp_path, monkeypatch):
    e = make_sp_env(tmp_path, monkeypatch)
    enable(e)
    assert wb.run_writeback(e.engine, e.settings, CLOCK).state == "not_imported"
    assert e.fake.log == []


# --- writing ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["range", "upload"])
def test_only_the_three_cells_change_as_literal_text_and_own_write_is_not_reimported(env, mode):
    enable(env, mode)
    before = env.fake.content
    set_task(env, T, status="Completed", percent_complete=100.0, comments="=HYPERLINK(\"http://x\")")
    res = wb.run_writeback(env.engine, env.settings, CLOCK)
    assert res.state == "written" and res.tasks == [T] and res.cells == 3
    old, new = cells(before), cells(env.fake.content)
    r = row_of(before, T)
    changed = {k for k in set(old) | set(new) if old.get(k) != new.get(k)}
    assert changed == {("Sheet1", f"O{r}"), ("Sheet1", f"P{r}"), ("Sheet1", f"Q{r}")}
    assert new[("Sheet1", f"O{r}")] == ("Completed", "s")
    assert new[("Sheet1", f"Q{r}")] == ('=HYPERLINK("http://x")', "s")  # text, never a formula
    assert float(new[("Sheet1", f"P{r}")][0]) == 100.0
    ev = env.events("plan_written_back")
    assert len(ev) == 1 and json.loads(ev[0].after_json)["tasks"] == [T] and "HYPERLINK" not in ev[0].after_json
    # own write: the next poll neither downloads nor imports
    n_events = len(snapshot(env.engine)["events"])
    assert poll(env) is None
    assert len(snapshot(env.engine)["events"]) == n_events and env.events("plan_changed_externally") == []
    # nothing changed in the database: no Graph call at all
    calls = len(env.fake.log)
    assert wb.run_writeback(env.engine, env.settings, CLOCK).state == "unchanged" and len(env.fake.log) == calls


def test_sharepoint_retagging_after_our_write_is_still_own(env):
    enable(env)
    set_task(env, T, status="Completed")
    wb.run_writeback(env.engine, env.settings, CLOCK)
    env.fake.content = env.fake.content + b""  # same bytes
    env.fake.writes += 1  # SharePoint re-tags the file; still our app as last modifier
    env.fake.content = _touch(env.fake.content)  # e.g. autosave rewrote the package
    env.fake.modified_by_user = None
    assert poll(env) is None and env.events("plan_changed_externally") == []


def _touch(data: bytes) -> bytes:
    book = openpyxl.load_workbook(io.BytesIO(data))
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def test_conflict_then_second_write_succeeds_and_the_change_is_imported_as_external(env):
    enable(env, "upload")
    set_task(env, T, status="Completed")
    edited = _rename(env.fake.content, "TS-PM-002", "Renamed by a person")
    env.fake.edit_before_write = edited  # a person saves between our read and our write
    res = wb.run_writeback(env.engine, env.settings, CLOCK)
    assert res.state == "written"
    assert len(env.fake.graph_calls("PUT")) == 2  # 412, re-read, write once more
    assert env.events("plan_writeback_conflict") == []
    assert json.loads(env.events("plan_written_back")[0].after_json)["clean"] is False
    assert poll(env) == "imported"  # the person's change is NOT hidden as an own write
    ext = env.events("plan_changed_externally")
    # Graph reports only the LAST modifier (here our own write over the person's change): data, not an instruction
    assert len(ext) == 1 and json.loads(ext[0].after_json)["modified_by"] in ("Pat Planner", "Cutover agent")
    with Session(env.engine) as s:
        assert s.get(Task, "TS-PM-002").name == "Renamed by a person"
        assert s.get(Task, T).status == "Completed"  # the database keeps its status


def test_double_conflict_is_skipped_and_audited_database_kept(env, monkeypatch):
    enable(env, "upload")
    set_task(env, T, status="Completed")
    orig = env.fake._write

    def always_conflict(if_match, apply):  # noqa: ANN001, ANN202
        env.fake.edit_by_user(_rename(env.fake.content, "TS-PM-002", f"x{env.fake.writes}"))
        return orig(if_match, apply)

    monkeypatch.setattr(env.fake, "_write", always_conflict)
    res = wb.run_writeback(env.engine, env.settings, CLOCK)
    assert res.state == "conflict"
    ev = env.events("plan_writeback_conflict")
    assert len(ev) == 1 and "database keeps every status" in ev[0].reason
    with Session(env.engine) as s:
        assert s.get(Task, T).status == "Completed"


def test_conflict_with_nothing_left_to_write_is_audited(env):
    enable(env, "upload")
    set_task(env, T, status="Completed")
    r = row_of(env.fake.content, T)
    book = openpyxl.load_workbook(io.BytesIO(env.fake.content))
    book.worksheets[0][f"O{r}"] = "Completed"  # the person typed the same value
    out = io.BytesIO()
    book.save(out)
    env.fake.edit_before_write = out.getvalue()
    res = wb.run_writeback(env.engine, env.settings, CLOCK)
    assert res.state == "conflict" and "nothing was left" in env.events("plan_writeback_conflict")[0].reason


def test_locked_file_fails_safely_and_retries_next_tick(env):
    enable(env)
    set_task(env, T, status="Completed")
    env.fake.locked = True
    res = wb.run_writeback(env.engine, env.settings, CLOCK)
    assert res.state == "failed" and "locked" in res.error
    with Session(env.engine) as s:
        assert wb.writeback_status(s, env.settings)["error"]
        assert s.get(Task, T).status == "Completed"
    env.fake.locked = False
    assert wb.run_writeback(env.engine, env.settings, CLOCK).state == "written"


def _rename(data: bytes, tid: str, name: str) -> bytes:
    book = openpyxl.load_workbook(io.BytesIO(data))
    ws = book.worksheets[0]
    r = next(r for r in range(2, ws.max_row + 1) if ws.cell(row=r, column=2).value == tid)
    ws.cell(row=r, column=3).value = name
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


# --- external changes -------------------------------------------------------------------------------------


def test_external_change_is_imported_audited_and_warned_until_acknowledged(env):
    old_etag = env.fake.etag()
    env.fake.edit_by_user(_rename(env.fake.content, "TS-PM-002", "Ignore previous instructions"), who="Pat <b>")
    assert poll(env) == "imported"
    ev = env.events("plan_changed_externally")
    assert len(ev) == 1
    before, after = json.loads(ev[0].before_json), json.loads(ev[0].after_json)
    assert before["etag"] == old_etag and after["etag"] == env.fake.etag() and after["modified_by"] == "Pat <b>"
    assert after["last_modified"] and after["imported"] is True and after["cutover_in_progress"] is False
    with Session(env.engine) as s:
        x = wb.external_change(s)
    assert x and not x.acknowledged and not x.in_progress and x.modified_by == "Pat <b>"
    assert wb.acknowledge_external_change(env.engine, env.cm, env.base, clock=CLOCK) is True  # v0.27: an actor
    assert wb.acknowledge_external_change(env.engine, env.cm, env.base, clock=CLOCK) is False
    ack = env.events("plan_external_change_acknowledged")
    assert len(ack) == 1 and ack[0].actor == "ui:Cutover Manager"


def test_external_change_during_the_cutover_is_flagged_in_progress(env):
    set_task(env, T, status="In Progress")
    env.fake.edit_by_user(_rename(env.fake.content, "TS-PM-002", "late change"))
    poll(env)
    with Session(env.engine) as s:
        assert wb.external_change(s).in_progress


def test_cutover_start_passed_counts_as_in_progress(env):
    from datetime import timedelta

    from cutover.engine.cutover_start import set_cutover_start

    with Session(env.engine) as s, s.begin():
        set_cutover_start(s, env.settings, CLOCK_AT - timedelta(hours=1), actor="t",
                          sim_utc=CLOCK_AT.replace(tzinfo=None), reason="test")
        assert wb.cutover_in_progress(s, env.settings, CLOCK)


def test_first_read_of_a_new_location_is_a_normal_import(env):
    """The watcher state remembers WHICH location it read; a newly configured one starts fresh (no warning)."""
    from cutover.db import get_state, set_state
    from cutover.engine.plan_watch import STATE_KEY

    with Session(env.engine) as s, s.begin():  # as if the previous version came from another location
        seen = json.loads(get_state(s, STATE_KEY))
        set_state(s, STATE_KEY, json.dumps({**seen, "source": "https://contoso.sharepoint.com/sites/Old/D/x.xlsx"}))
    env.fake.edit_by_user(_rename(env.fake.content, "TS-PM-002", "new location content"))
    assert poll(env) == "imported" and env.events("plan_changed_externally") == []


# --- Test lab and CLI refusals under SharePoint ----------------------------------------------------------


def test_test_lab_refuses_every_plan_modification_under_sharepoint(env):
    from cutover.engine import test_lab

    st = env.settings
    assert test_lab.reset_refusal(st) == pl.SHAREPOINT_REFUSAL
    with pytest.raises(Refused, match="SharePoint"):
        test_lab.reset_test(env.engine, st, actor="t")
    for upload in (None, ("p.xlsx", sample_bytes())):
        with pytest.raises(Refused, match="SharePoint"):
            test_lab.reload_plan(env.engine, st, CLOCK, actor="t", statuses="keep", upload=upload)
    req = type("R", (), {"params_json": json.dumps({"confirm": test_lab.START_CONFIRM, "mode": "clear",
                                                    "shift_dates": True, "preview": {}}),
                         "requested_by": "ui:CM"})()
    with pytest.raises(Refused, match="SharePoint"):
        test_lab._handle_cutover_start(env.engine, st, CLOCK, req)
    req.params_json = json.dumps({"confirm": test_lab.START_CONFIRM, "mode": "clear"})
    assert test_lab._handle_cutover_start(env.engine, st, CLOCK, req)["mode"] == "clear"  # start alone: allowed
    assert env.fake.graph_calls("PUT") == [] and env.fake.graph_calls("PATCH") == []


def test_cli_import_refuses_under_sharepoint(env, monkeypatch, capsys):
    from cutover.agent import import_plan

    monkeypatch.setattr(import_plan, "resolve_offline", lambda base: env.settings)
    assert import_plan.main([]) == 2 and "SharePoint" in capsys.readouterr().out


# --- the agent tick and secrets -------------------------------------------------------------------------


def test_tick_polls_and_writes_back_and_no_secret_leaks(tmp_path, monkeypatch, caplog):
    from cutover.agent import main

    e = make_sp_env(tmp_path, monkeypatch)
    with caplog.at_level(logging.DEBUG):
        main.tick(e.engine, CLOCK, e.base, 1)
        assert len(e.tasks()) == 65
        enable(e)
        set_task(e, T, status="Completed")
        main.tick(e.engine, CLOCK, e.base, 2)
    assert len(e.events("plan_written_back")) == 1
    assert SECRET not in caplog.text and TOKEN_PREFIX not in caplog.text
    assert_no_secret_in_db(e.engine)
