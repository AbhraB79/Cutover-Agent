"""v0.24 plan location: validation, precedence, Admin writes (typed confirmation), read-only Test source,
the resolver (same object when nothing is configured), failures, size caps, fail-closed, the agent tick."""

from __future__ import annotations

import json
import logging
import os
import shutil
import zipfile
from pathlib import Path

import pytest
from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from cutover.adapters import plan_excel
from cutover.adapters.plan_excel import ExcelPlanSource, PlanTooLarge, check_workbook_limits
from cutover.adapters.plan_fetch import LocalFileSource, PlanLocationError
from cutover.config import Settings
from cutover.db import AppState, ClientSetting, Event, Task, init_db, make_engine
from cutover.engine import client_settings as cs
from cutover.engine import plan_location as pl
from cutover.engine.admin_access import AdminActor, admin_token
from cutover.engine.cm_access import CutoverManagerAccessError, CutoverManagerActor, cm_token
from cutover.engine.control_requests import MAX_PAYLOAD_BYTES
from cutover.engine.plan_watch import check_plan_file
from cutover.engine.runtime_config import fail_closed, resolve_offline, resolve_settings
from plan_contract import CLOCK_AT, snapshot
from plan_helpers import SAMPLE_PLAN, FixedClock, write_plan

PW = "admin-pw"


def _aged(path: Path) -> Path:
    os.utime(path, (os.path.getmtime(path) - 120,) * 2)
    return path


@pytest.fixture
def env(tmp_path):
    folder = tmp_path / "plan"
    folder.mkdir()
    main = folder / "cutover_plan.xlsx"
    shutil.copyfile(SAMPLE_PLAN, main)
    other = folder / "other plan.xlsx"
    write_plan(other, [{"Task ID": "N1", "Task Name": "new", "Duration": "1h"},
                       {"Task ID": "TS-PM-001", "Task Name": "kept", "Duration": "1h"}])
    for p in (main, other):
        _aged(p)
    db = tmp_path / "c.db"
    engine = make_engine(f"sqlite:///{db}")
    init_db(engine)
    settings = Settings(admin_password=SecretStr(PW), ui_admin_password=SecretStr(PW), plan_path=str(main),
                        database_url=f"sqlite:///{db}")
    yield engine, settings, CutoverManagerActor(token=cm_token(PW)), folder  # v0.27: plan writers are CM only
    engine.dispose()


def _import_main(engine, settings):  # noqa: ANN001, ANN202
    return check_plan_file(engine, settings, FixedClock(CLOCK_AT))


def _counts(engine) -> dict:  # noqa: ANN001
    with Session(engine) as s:
        return {m.__tablename__: s.scalar(select(func.count()).select_from(m)) for m in (Task, Event, ClientSetting,
                                                                                         AppState)}


# --- validation -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("bad", ["", "../x.xlsx", "/etc/x.xlsx", "a/b.xlsx", "a\\b.xlsx", "x.xlsm", "x.xls",
                                 ".hidden.xlsx", ".~plan-x.xlsx", "x..xlsx", "x.xlsx ", " x.xlsx", "a\x00.xlsx",
                                 "a‮b.xlsx", "C:x.xlsx", "x" * 101 + ".xlsx", pl.UNRESOLVED_NAME])
def test_location_validator_refuses(bad):
    with pytest.raises(cs.SettingError):
        cs.validate_plan_location(bad)


@pytest.mark.parametrize("ok", ["cutover_plan.xlsx", "Plan v2 - final.xlsx", "PLAN.XLSX", "a.b-c_d.xlsx"])
def test_location_validator_accepts(ok):
    assert cs.validate_plan_location(ok) == ok


def test_source_type_local_or_sharepoint():
    """v0.24: local only; v0.26 (1c): sharepoint too. Test fakes are never valid."""
    assert cs.validate_plan_source_type("local") == "local"
    assert cs.validate_plan_source_type("sharepoint") == "sharepoint"
    for bad in ("fake_remote", "", "LOCAL", "smartsheet"):
        with pytest.raises(cs.SettingError):
            cs.validate_plan_source_type(bad)


def test_plan_keys_never_map_onto_protected_settings():
    assert {"plan_path", "plan_provider"} <= cs.PROTECTED
    for key in (cs.PLAN_SOURCE_TYPE, cs.PLAN_LOCATION):
        spec = cs.EDITABLE[key]
        assert spec.env_field is None and key.replace(".", "_") not in cs.PROTECTED


# --- precedence and the resolver ------------------------------------------------------------------------


def test_nothing_configured_is_plan_path_and_the_same_settings_object(env):
    engine, settings, _, folder = env
    with Session(engine) as s:
        eff = pl.effective_plan(s, settings)
        assert (eff.path, eff.origin, eff.source_type) == (Path(settings.plan_path), pl.ORIGIN_ENV, "local")
        assert pl.with_plan_path(s, settings) is settings
        assert resolve_settings(s, settings) is settings
        from cutover.engine.allowlist import resolve_settings as alias

        assert alias(s, settings) is settings


def test_admin_value_wins_and_only_plan_path_changes(env):
    engine, settings, cm, folder = env
    with Session(engine) as s, s.begin():
        pl.set_location(s, cm, settings, "other plan.xlsx")  # no tasks yet: no confirmation needed
    with Session(engine) as s:
        resolved = resolve_settings(s, settings)
        eff = pl.effective_plan(s, settings)
    assert resolved is not settings and resolved.plan_path == str(folder / "other plan.xlsx")
    assert resolved.model_dump(exclude={"plan_path"}) == settings.model_dump(exclude={"plan_path"})
    assert eff.origin == pl.ORIGIN_ADMIN and settings.plan_path.endswith("cutover_plan.xlsx")


def test_invalid_db_value_is_ignored_with_a_key_only_warning(env, caplog):
    engine, settings, _, _ = env
    with Session(engine) as s, s.begin():
        s.add(ClientSetting(key=cs.PLAN_LOCATION, value="../../etc/passwd.xlsx", updated_by="x",
                            updated_utc=CLOCK_AT.replace(tzinfo=None)))
    with caplog.at_level(logging.WARNING), Session(engine) as s:
        assert pl.effective_plan(s, settings).origin == pl.ORIGIN_ENV
        assert resolve_settings(s, settings) is settings
    text = " ".join(r.getMessage() + json.dumps(getattr(r, "fields", {})) for r in caplog.records)
    assert "plan.location" in text and "passwd" not in text


def test_resolve_offline(env, tmp_path):
    engine, settings, cm, folder = env
    assert resolve_offline(settings.model_copy(update={"database_url": f"sqlite:///{tmp_path / 'none.db'}"})) \
        .plan_path == settings.plan_path
    assert resolve_offline(settings) is settings
    with Session(engine) as s, s.begin():
        pl.set_location(s, cm, settings, "other plan.xlsx")
    assert resolve_offline(settings).plan_path == str(folder / "other plan.xlsx")


# --- Cutover Manager writes (v0.27; Admin before) ---------------------------------------------------


def test_change_with_tasks_needs_the_typed_word_and_is_audited(env):
    engine, settings, cm, folder = env
    assert _import_main(engine, settings) == "imported"
    with Session(engine) as s, s.begin():
        for word in (None, "", "change plan", "YES"):
            with pytest.raises(cs.SettingError, match="CHANGE PLAN"):
                pl.set_location(s, cm, settings, "other plan.xlsx", confirm=word)
    with Session(engine) as s:
        assert s.get(ClientSetting, cs.PLAN_LOCATION) is None
    with Session(engine) as s, s.begin():
        pl.set_location(s, cm, settings, "other plan.xlsx", confirm=pl.CONFIRM_WORD)
    with Session(engine) as s:
        ev = s.scalars(select(Event).where(Event.event_type == "client_setting_changed")).all()
    assert len(ev) == 1 and ev[0].entity_id == cs.PLAN_LOCATION
    assert json.loads(ev[0].after_json) == {"value": "other plan.xlsx"} and ev[0].actor == cm.audit_actor
    # the same file again is no change: no confirmation, no event
    with Session(engine) as s, s.begin():
        pl.set_location(s, cm, settings, "other plan.xlsx")
    # back to .env needs the word as well while tasks exist
    with Session(engine) as s, s.begin(), pytest.raises(cs.SettingError):
        pl.clear_location(s, cm, settings)
    with Session(engine) as s, s.begin():
        assert pl.clear_location(s, cm, settings, confirm=pl.CONFIRM_WORD) == "other plan.xlsx"


def test_picking_the_file_already_in_force_needs_no_word(env):
    engine, settings, cm, _ = env
    _import_main(engine, settings)
    with Session(engine) as s, s.begin():
        pl.set_location(s, cm, settings, "cutover_plan.xlsx")


def test_set_refuses_missing_bad_and_outside_files(env, tmp_path):
    engine, settings, cm, folder = env
    outside = tmp_path / "outside.xlsx"
    shutil.copyfile(SAMPLE_PLAN, outside)
    (folder / "link.xlsx").symlink_to(outside)
    with Session(engine) as s, s.begin():
        for name in ("missing.xlsx", "../outside.xlsx", str(outside), "link.xlsx"):
            with pytest.raises(cs.SettingError):
                pl.set_location(s, cm, settings, name)
    assert "link.xlsx" not in pl.candidate_files(settings)


def test_cutover_manager_only(env):
    """v0.27 (was test_admin_only): the plan-location writers are Cutover Manager only; a VERIFIED Admin is
    refused too (separation of duties), as are forged / stale Cutover Manager actors."""
    engine, settings, _, _ = env
    for bad in (AdminActor(token=""), AdminActor(token=admin_token("wrong")), AdminActor(token=admin_token(PW)),
                CutoverManagerActor(token=""), CutoverManagerActor(token=cm_token("wrong"))):
        with Session(engine) as s:
            for call in (lambda: pl.set_location(s, bad, settings, "other plan.xlsx"),
                         lambda: pl.clear_location(s, bad, settings),
                         lambda: pl.probe_location(s, bad, settings, "other plan.xlsx")):
                with pytest.raises(CutoverManagerAccessError):
                    call()


def test_candidate_files_lists_only_valid_xlsx_files(env):
    _, settings, _, folder = env
    (folder / "notes.txt").write_text("x")
    (folder / ".~plan-tmp.xlsx").write_bytes(b"x")
    (folder / "macro.xlsm").write_bytes(b"x")
    (folder / "sub.xlsx").mkdir()
    assert pl.candidate_files(settings) == ["cutover_plan.xlsx", "other plan.xlsx"]


# --- Test source: read-only ------------------------------------------------------------------------------


def test_probe_counts_adds_and_removals_and_writes_nothing(env):
    engine, settings, cm, folder = env
    _import_main(engine, settings)
    before, counts = snapshot(engine), _counts(engine)
    with Session(engine) as s:
        r = pl.probe_location(s, cm, settings, "other plan.xlsx")
    assert r.ok and r.tasks == 2 and r.would_add == 1 and r.would_remove == 64 and r.size and r.version
    with Session(engine) as s:
        same = pl.probe_location(s, cm, settings, "cutover_plan.xlsx")
    assert same.ok and same.tasks == 65 and same.would_add == 0 and same.would_remove == 0
    assert snapshot(engine) == before and _counts(engine) == counts


def test_probe_reports_wrong_headers_missing_and_too_large(env, monkeypatch):
    engine, settings, cm, folder = env
    write_plan(folder / "bad.xlsx", [{"Task ID": "A", "Task Name": "=cmd|' /C calc'!A0"}],
               headers=["Task ID", "Task Name"])
    counts = _counts(engine)
    with Session(engine) as s:
        bad = pl.probe_location(s, cm, settings, "bad.xlsx")
        missing = pl.probe_location(s, cm, settings, "gone.xlsx")
        refused = pl.probe_location(s, cm, settings, "../x.xlsx")
    assert not bad.ok and set(bad.missing_headers) == {"System Details", "Cutover Phase", "Predecessors"}
    assert "calc" not in repr(bad)  # never cell text
    assert not missing.ok and missing.error == "file not found"
    assert not refused.ok and "path" in refused.error
    monkeypatch.setattr(plan_excel, "MAX_PLAN_BYTES", 100)
    with Session(engine) as s:
        big = pl.probe_location(s, cm, settings, "cutover_plan.xlsx")
    assert not big.ok and "PlanTooLarge" in big.error
    assert _counts(engine) == counts


# --- size caps -----------------------------------------------------------------------------------------


def test_caps_are_checked_before_openpyxl(tmp_path, monkeypatch):
    path = tmp_path / "p.xlsx"
    shutil.copyfile(SAMPLE_PLAN, path)
    assert plan_excel.MAX_PLAN_BYTES == MAX_PAYLOAD_BYTES == 10 * 1024 * 1024
    assert plan_excel.MAX_PLAN_UNZIPPED_BYTES == 100 * 1024 * 1024

    def boom(*a, **k):  # noqa: ANN002, ANN003, ANN202
        raise AssertionError("openpyxl must not open an oversized file")

    monkeypatch.setattr(plan_excel.openpyxl, "load_workbook", boom)
    src = ExcelPlanSource(path)
    monkeypatch.setattr(plan_excel, "MAX_PLAN_BYTES", 100)
    for call in (src.load_tasks, lambda: src.update_task("TS-PM-001", {"status": "x"}),
                 lambda: src.shift_dates(__import__("datetime").timedelta(hours=1), Settings().tz)):
        with pytest.raises(PlanTooLarge, match="too large"):
            call()
    monkeypatch.setattr(plan_excel, "MAX_PLAN_BYTES", 10 * 1024 * 1024)
    monkeypatch.setattr(plan_excel, "MAX_PLAN_UNZIPPED_BYTES", 1000)
    with pytest.raises(PlanTooLarge, match="unzipped"):
        src.load_tasks()


def test_zip_bomb_is_refused_by_its_unzipped_size(tmp_path):
    bomb = tmp_path / "bomb.xlsx"
    with zipfile.ZipFile(bomb, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/worksheets/sheet1.xml", b"\0" * (101 * 1024 * 1024))
    assert bomb.stat().st_size < 1024 * 1024
    with pytest.raises(PlanTooLarge, match="unzipped"):
        check_workbook_limits(bomb)


def test_missing_and_non_zip_files_keep_the_old_errors(tmp_path):
    check_workbook_limits(tmp_path / "nope.xlsx")  # openpyxl raises its own error, as before
    (tmp_path / "junk.xlsx").write_bytes(b"not a zip")
    check_workbook_limits(tmp_path / "junk.xlsx")


# --- failures in the agent's plan watcher: keep the last good plan, show the error ----------------------


def _last(engine) -> dict:  # noqa: ANN001
    with Session(engine) as s:
        return pl.last_read(s) or {}


def _tasks_and_deps(engine) -> dict:  # noqa: ANN001
    snap = snapshot(engine)
    return {k: snap[k] for k in ("tasks", "task_deps", "people", "support_teams")}


def test_watch_failures_keep_the_last_good_plan(env, monkeypatch):
    engine, settings, _, folder = env
    clock = FixedClock(CLOCK_AT)
    assert _import_main(engine, settings) == "imported"
    lr = _last(engine)
    assert lr["ok"] and lr["tasks"] == 65 and lr["label"] == "cutover_plan.xlsx" and lr["type"] == "local"
    good = _tasks_and_deps(engine)
    main = Path(settings.plan_path)

    # missing
    main.rename(folder / "away.xlsx")
    assert check_plan_file(engine, settings, clock) is None
    assert _last(engine)["error"] == "file not found" and not _last(engine)["ok"]
    assert _tasks_and_deps(engine) == good
    (folder / "away.xlsx").rename(main)
    assert check_plan_file(engine, settings, clock) is None  # same content: no re-import ...
    assert _last(engine)["ok"] and _last(engine)["tasks"] == 65  # ... but the last read is repaired

    # wrong headers
    write_plan(main, [{"Task ID": "A"}], headers=["Task ID", "Task Name"])
    _aged(main)
    assert check_plan_file(engine, settings, clock) == "failed"
    assert not _last(engine)["ok"] and "Required column(s) missing" in _last(engine)["error"]
    assert _tasks_and_deps(engine) == good

    # unreadable (not a workbook)
    main.write_bytes(b"garbage")
    _aged(main)
    assert check_plan_file(engine, settings, clock) == "failed" and not _last(engine)["ok"]
    assert _tasks_and_deps(engine) == good

    # too large
    shutil.copyfile(SAMPLE_PLAN, main)
    _aged(main)
    monkeypatch.setattr(plan_excel, "MAX_PLAN_BYTES", 100)
    assert check_plan_file(engine, settings, clock) == "failed"
    assert "PlanTooLarge" in _last(engine)["error"]
    assert _tasks_and_deps(engine) == good

    # locked: reading the file fails; the step reports it, the plan stays
    monkeypatch.setattr(plan_excel, "MAX_PLAN_BYTES", 10 * 1024 * 1024)
    write_plan(main, [{"Task ID": "Z"}])
    _aged(main)

    def locked(self):  # noqa: ANN001, ANN202
        raise PermissionError("locked by another user")

    monkeypatch.setattr("cutover.adapters.plan_fetch.FetchedPlan.sha256", locked)
    with pytest.raises(PermissionError):
        check_plan_file(engine, settings, clock)
    assert "PermissionError" in _last(engine)["error"]
    assert _tasks_and_deps(engine) == good


def test_location_outside_the_folder_is_refused_by_the_fetcher(tmp_path):
    folder = tmp_path / "plan"
    folder.mkdir()
    outside = tmp_path / "x.xlsx"
    shutil.copyfile(SAMPLE_PLAN, outside)
    (folder / "x.xlsx").symlink_to(outside)
    with pytest.raises(PlanLocationError):
        LocalFileSource(folder / "x.xlsx", folder).stat()
    assert LocalFileSource(outside).stat() is not None  # PLAN_PATH from .env: trusted as configured


# --- fail closed and the agent tick ----------------------------------------------------------------------


def test_fail_closed_reads_and_writes_no_plan(env):
    engine, settings, _, _ = env
    closed = fail_closed(settings)
    assert closed.allowlist_emails == [] and Path(closed.plan_path).name == pl.UNRESOLVED_NAME
    assert Path(closed.plan_path).parent == Path(settings.plan_path).parent
    with pytest.raises(cs.SettingError):
        cs.validate_plan_location(Path(closed.plan_path).name)
    counts = _counts(engine)
    assert check_plan_file(engine, closed, FixedClock(CLOCK_AT)) is None
    assert _counts(engine) == counts


def test_agent_tick_reads_and_writes_the_file_in_force(env):
    from cutover.agent import main

    engine, settings, cm, folder = env
    clock = FixedClock(CLOCK_AT)
    with Session(engine) as s, s.begin():
        pl.set_location(s, cm, settings, "other plan.xlsx")
    main.tick(engine, clock, settings, 1, plan_source=ExcelPlanSource(settings.plan_path))
    with Session(engine) as s:
        assert sorted(s.scalars(select(Task.task_id))) == ["N1", "TS-PM-001"]
    with Session(engine) as s:
        resolved = resolve_settings(s, settings)
    src = main._tick_plan_source(ExcelPlanSource(settings.plan_path), settings.plan_path, resolved)
    assert src.path == folder / "other plan.xlsx"  # write-back targets the file in force
    same = ExcelPlanSource(settings.plan_path)
    assert main._tick_plan_source(same, settings.plan_path, settings) is same  # nothing set: unchanged


def test_test_lab_reload_uploads_into_the_file_in_force(env):
    from cutover.engine.test_lab import reload_plan

    engine, settings, cm, folder = env
    with Session(engine) as s, s.begin():
        pl.set_location(s, cm, settings, "other plan.xlsx")
    with Session(engine) as s:
        resolved = resolve_settings(s, settings)
    main_bytes = Path(settings.plan_path).read_bytes()
    reload_plan(engine, resolved, FixedClock(CLOCK_AT), actor="t", statuses="keep",
                upload=("new.xlsx", SAMPLE_PLAN.read_bytes()))
    assert (folder / "other plan.xlsx").read_bytes() == SAMPLE_PLAN.read_bytes()
    assert Path(settings.plan_path).read_bytes() == main_bytes  # PLAN_PATH untouched
