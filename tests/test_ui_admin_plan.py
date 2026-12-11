"""v0.24 "Plan source" section and the Status line (AppTest). v0.27: the section moved from the Admin tab to the
Cutover Manager's Production Cutover page (same assertions, page and widget keys changed on purpose); the
Admin keeps a read-only line without controls.

Test source writes nothing; Save needs the typed CHANGE PLAN while tasks exist; the Admin cannot reach the
controls and the Cutover Manager (even unlocked) cannot open the Admin page.
"""

from __future__ import annotations

import os
import shutil
from datetime import UTC, datetime
from pathlib import Path

import pytest
import streamlit as st
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from streamlit.testing.v1 import AppTest

from cutover.config import get_settings
from cutover.db import AppState, ClientSetting, Event, Task, init_db, make_engine
from cutover.engine import client_settings as cs
from cutover.engine.admin_access import ADMIN_VIEWER, admin_token
from cutover.engine.plan_location import CONFIRM_WORD
from cutover.engine.plan_watch import check_plan_file
from cutover.ui.guard import ADMIN_SESSION_KEY
from plan_helpers import SAMPLE_PLAN, FixedClock, write_plan
from ui_helpers import as_viewer

SRC = Path(__file__).resolve().parents[1] / "src" / "cutover"
ADMIN_PAGE = str(SRC / "ui" / "views" / "admin.py")
STATUS = str(SRC / "ui" / "views" / "status.py")
PC_PAGE = str(SRC / "ui" / "views" / "production_cutover.py")  # v0.27
APW = "admin-secret-pw"
CLOCK = FixedClock(datetime(2026, 12, 5, 3, 0, tzinfo=UTC))


@pytest.fixture
def ui(tmp_path, monkeypatch):
    folder = tmp_path / "plan"
    folder.mkdir()
    main = folder / "cutover_plan.xlsx"
    shutil.copyfile(SAMPLE_PLAN, main)
    write_plan(folder / "other.xlsx", [{"Task ID": "N1", "Task Name": "n", "Duration": "1h"}])
    write_plan(folder / "broken.xlsx", [{"Task ID": "A"}], headers=["Task ID", "Task Name"])
    for p in folder.iterdir():
        t = p.stat().st_mtime - 120
        os.utime(p, (t, t))
    db = tmp_path / "db.sqlite"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db}")
    monkeypatch.setenv("PLAN_PATH", str(main))
    monkeypatch.setenv("ADMIN_PASSWORD", APW)
    monkeypatch.setenv("FILE_STORE_DIR", str(tmp_path / "files"))
    get_settings.cache_clear()
    st.cache_resource.clear()
    engine = make_engine(f"sqlite:///{db}")
    init_db(engine)
    yield engine, folder
    engine.dispose()
    get_settings.cache_clear()
    st.cache_resource.clear()


def admin() -> AppTest:
    at = as_viewer(AppTest.from_file(ADMIN_PAGE, default_timeout=30), ADMIN_VIEWER)
    at.session_state[ADMIN_SESSION_KEY] = admin_token(APW)
    return at


def cm() -> AppTest:
    """v0.27: the plan-source controls are on the Production Cutover page (unlocked Cutover Manager)."""
    return as_viewer(AppTest.from_file(PC_PAGE, default_timeout=30), "Cutover Manager", unlocked=True)


def counts(engine) -> dict:  # noqa: ANN001
    with Session(engine) as s:
        return {m.__tablename__: s.scalar(select(func.count()).select_from(m))
                for m in (Task, Event, ClientSetting, AppState)}


def button(at: AppTest, key: str):  # noqa: ANN201
    return next(b for b in at.button if b.key == key)


def plain(text: str) -> str:
    return str(text).replace("\\", "")  # md_escape backslashes off


def texts(at: AppTest) -> str:
    return " ".join(plain(x.value) for kind in (at.markdown, at.caption, at.error, at.success, at.warning)
                    for x in kind)


def test_section_shows_env_source_and_the_source_type_choice(ui):
    engine, _ = ui
    check_plan_file(engine, get_settings(), CLOCK)
    at = cm().run()
    assert not at.exception
    radio = next(r for r in at.radio if r.key == "pc_plan_type")  # v0.26: SharePoint is selectable
    assert not radio.disabled and radio.options == ["Local file", "SharePoint"] and radio.value == "Local file"
    assert "cutover_plan.xlsx" in texts(at) and ".env PLAN_PATH" in texts(at)
    tiles = {m.label: m.value for m in at.metric}
    assert tiles["Result"] == "ok" and tiles["Tasks found"] == "65"
    assert next(s for s in at.selectbox if s.key == "pc_plan_pick").options == ["broken.xlsx", "cutover_plan.xlsx",
                                                                                 "other.xlsx"]


def test_test_source_writes_nothing_and_shows_counts(ui):
    engine, _ = ui
    check_plan_file(engine, get_settings(), CLOCK)
    before = counts(engine)
    at = cm().run()
    next(s for s in at.selectbox if s.key == "pc_plan_pick").set_value("other.xlsx").run()
    button(at, "pc_plan_test").click().run()
    assert not at.exception
    tiles = {m.label: m.value for m in at.metric}
    assert tiles["Would be added"] == "1" and tiles["Would be marked removed"] == "65"
    next(s for s in at.selectbox if s.key == "pc_plan_pick").set_value("broken.xlsx").run()
    button(at, "pc_plan_test").click().run()
    assert "Not usable" in texts(at) and "Predecessors" in texts(at)
    assert counts(engine) == before


def test_save_needs_the_typed_word_while_tasks_exist(ui):
    engine, folder = ui
    check_plan_file(engine, get_settings(), CLOCK)
    at = cm().run()
    next(s for s in at.selectbox if s.key == "pc_plan_pick").set_value("other.xlsx").run()
    button(at, "pc_plan_save").click().run()
    assert any(CONFIRM_WORD in e.value for e in at.error)
    with Session(engine) as s:
        assert s.get(ClientSetting, cs.PLAN_LOCATION) is None
    next(t for t in at.text_input if t.key == "pc_plan_word").set_value(CONFIRM_WORD).run()
    button(at, "pc_plan_save").click().run()
    assert not at.exception
    with Session(engine) as s:
        assert s.get(ClientSetting, cs.PLAN_LOCATION).value == "other.xlsx"
        assert s.scalar(select(func.count()).select_from(Event).where(
            Event.event_type == "client_setting_changed")) == 1
    assert (folder / "cutover_plan.xlsx").exists()  # nothing is deleted or rewritten


def test_without_tasks_no_word_is_asked(ui):
    engine, _ = ui
    at = cm().run()
    assert not any(t.key == "pc_plan_word" for t in at.text_input)
    next(s for s in at.selectbox if s.key == "pc_plan_pick").set_value("other.xlsx").run()
    button(at, "pc_plan_save").click().run()
    with Session(engine) as s:
        assert s.get(ClientSetting, cs.PLAN_LOCATION).value == "other.xlsx"


def test_cutover_manager_cannot_open_the_admin_page(ui):
    at = as_viewer(AppTest.from_file(ADMIN_PAGE, default_timeout=30), "Cutover Manager", unlocked=True).run()
    assert not any(b.key == "adm_plan_save" for b in at.button)
    assert any("Access denied" in e.value for e in at.error)  # v0.27: and the page itself refuses


PLAN_CONTROL_KEYS = {"plan_type", "plan_pick", "plan_test", "plan_save", "plan_clear", "plan_to_local",
                     "plan_word", "sp_url", "sp_poll", "sp_test", "sp_save", "sp_word", "wb_on", "wb_off", "wb_word",
                     "ack_external"}


def _widget_keys(at: AppTest) -> set[str]:
    return {w.key for kind in (at.button, at.radio, at.selectbox, at.text_input, at.number_input) for w in kind
            if w.key}


def test_admin_sees_a_read_only_plan_line_and_no_plan_control(ui):
    """v0.27 separation of duties: status (source, location, last read, result, external-change flag), no control."""
    engine, _ = ui
    check_plan_file(engine, get_settings(), CLOCK)
    at = admin().run()
    assert not at.exception
    line = next(plain(c.value) for c in at.caption if "Plan source:" in plain(c.value))
    assert "Local file" in line and "cutover_plan.xlsx (.env PLAN_PATH)" in line and " ok " in line
    assert "External change not yet acknowledged: **no**" in texts(at)
    keys = _widget_keys(at)
    assert not {f"adm_{k}" for k in PLAN_CONTROL_KEYS} & keys and not any(k.startswith("pc_") for k in keys)


@pytest.mark.parametrize("role", [ADMIN_VIEWER, "Leadership", "Workstream Lead", "Assignee", "Cutover Manager"])
def test_only_the_unlocked_cutover_manager_opens_production_cutover(ui, role):
    at = as_viewer(AppTest.from_file(PC_PAGE, default_timeout=30), role, email="x@example.com", stream="Basis")
    if role == ADMIN_VIEWER:
        at.session_state[ADMIN_SESSION_KEY] = admin_token(APW)  # a fully unlocked Admin is still refused
    at.run()
    assert any("Access denied" in e.value for e in at.error)
    assert not any(k.startswith("pc_") for k in _widget_keys(at))


def test_status_line(ui):
    engine, folder = ui
    status = as_viewer(AppTest.from_file(STATUS, default_timeout=30), "Cutover Manager", unlocked=True)
    at = status.run()
    assert any("Plan source: Local file" in plain(c.value) and "not read by the agent yet" in plain(c.value)
               for c in at.caption)
    check_plan_file(engine, get_settings(), CLOCK)
    at = as_viewer(AppTest.from_file(STATUS, default_timeout=30), "Cutover Manager", unlocked=True).run()
    line = next(plain(c.value) for c in at.caption if "Plan source" in c.value)
    assert "cutover_plan.xlsx (.env PLAN_PATH)" in line and "65 tasks" in line and " ok " in line
    (folder / "cutover_plan.xlsx").unlink()
    check_plan_file(engine, get_settings(), CLOCK)
    at = as_viewer(AppTest.from_file(STATUS, default_timeout=30), "Cutover Manager", unlocked=True).run()
    assert any("Plan source" in w.value and "file not found" in plain(w.value) for w in at.warning)
