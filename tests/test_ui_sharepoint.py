"""v0.26 Admin "Microsoft connection" and SharePoint "Plan source", Status / Dashboard / Plan / Test lab under a
SharePoint source (AppTest, MS_GRAPH_MODE=mock: no network, every screen says MOCK).
v0.27: the plan source + write-back + Acknowledge moved to the Cutover Manager's Production Cutover page (same
assertions; page and widget keys changed on purpose); the Microsoft connection stays with the Admin."""

from __future__ import annotations

import io
import os
import shutil
from datetime import UTC, datetime
from pathlib import Path

import openpyxl
import pytest
import streamlit as st
from cryptography.fernet import Fernet
from sqlalchemy import select
from sqlalchemy.orm import Session
from streamlit.testing.v1 import AppTest

from cutover.config import get_settings
from cutover.db import ClientSetting, Event, init_db, make_engine
from cutover.engine import client_settings as cs
from cutover.engine.admin_access import ADMIN_VIEWER, admin_token
from cutover.engine.plan_location import CONFIRM_WORD
from cutover.engine.plan_watch import check_plan_file, check_plan_source
from cutover.engine.plan_writeback import ENABLE_WORD
from cutover.engine.runtime_config import resolve_settings
from cutover.ui.guard import ADMIN_SESSION_KEY
from plan_helpers import SAMPLE_PLAN, FixedClock
from ui_helpers import as_viewer

pytestmark = pytest.mark.usefixtures("no_network")
VIEWS = Path(__file__).resolve().parents[1] / "src" / "cutover" / "ui" / "views"
ADMIN_PAGE, STATUS, DASHBOARD = str(VIEWS / "admin.py"), str(VIEWS / "status.py"), str(VIEWS / "dashboard.py")
PLAN_PAGE, LAB = str(VIEWS / "plan.py"), str(VIEWS / "test_lab.py")
PC_PAGE = str(VIEWS / "production_cutover.py")  # v0.27
APW = "admin-secret-pw"
TENANT, CLIENT = "11111111-2222-3333-4444-555555555555", "66666666-7777-8888-9999-000000000000"
SECRET = "ui-s3cret~value-0123456789"
URL = "https://contoso.sharepoint.com/sites/Cutover/Shared Documents/cutover_plan.xlsx"
CLOCK = FixedClock(datetime(2026, 12, 5, 3, 0, tzinfo=UTC))


@pytest.fixture
def ui(tmp_path, monkeypatch):
    (tmp_path / "plan").mkdir()
    (tmp_path / "mock").mkdir()
    shutil.copyfile(SAMPLE_PLAN, tmp_path / "plan" / "cutover_plan.xlsx")
    shutil.copyfile(SAMPLE_PLAN, tmp_path / "mock" / "cutover_plan.xlsx")
    for p in (tmp_path / "plan").iterdir():
        t = p.stat().st_mtime - 120
        os.utime(p, (t, t))
    db = tmp_path / "db.sqlite"
    for k, v in {"DATABASE_URL": f"sqlite:///{db}", "PLAN_PATH": str(tmp_path / "plan" / "cutover_plan.xlsx"),
                 "ADMIN_PASSWORD": APW, "SECRETS_ENCRYPTION_KEY": Fernet.generate_key().decode(),
                 "FILE_STORE_DIR": str(tmp_path / "files"), "MS_GRAPH_MODE": "mock",
                 "MS_MOCK_DIR": str(tmp_path / "mock")}.items():
        monkeypatch.setenv(k, v)
    get_settings.cache_clear()
    st.cache_resource.clear()
    engine = make_engine(f"sqlite:///{db}")
    init_db(engine)
    check_plan_file(engine, get_settings(), CLOCK)  # 65 tasks from the local plan
    yield engine, tmp_path
    engine.dispose()
    get_settings.cache_clear()
    st.cache_resource.clear()


def admin() -> AppTest:
    at = as_viewer(AppTest.from_file(ADMIN_PAGE, default_timeout=30), ADMIN_VIEWER)
    at.session_state[ADMIN_SESSION_KEY] = admin_token(APW)
    return at


def cm(page: str) -> AppTest:
    return as_viewer(AppTest.from_file(page, default_timeout=30), "Cutover Manager", unlocked=True)


def plain(text: str) -> str:
    return str(text).replace("\\", "")


def texts(at: AppTest) -> str:
    kinds = (at.markdown, at.caption, at.error, at.success, at.warning, at.info, at.text_input)
    return " ".join(plain(x.value) for kind in kinds for x in kind) + " " + " ".join(
        f"{m.label} {m.value}" for m in at.metric)


def widget(at: AppTest, kind: str, key: str):  # noqa: ANN201
    return next(w for w in getattr(at, kind) if w.key == key)


def configure_sharepoint() -> AppTest:
    """v0.27 separation of duties: the Admin saves the Microsoft connection IDs, then the Cutover Manager sets the
    SharePoint source on the Production Cutover page. Returns that page."""
    at = admin().run()
    widget(at, "text_input", "adm_ms_tenant").set_value(TENANT)
    widget(at, "text_input", "adm_ms_client").set_value(CLIENT)
    widget(at, "button", "adm_ms_save_ids").click().run()
    at = cm(PC_PAGE).run()
    widget(at, "radio", "pc_plan_type").set_value("SharePoint (MOCK)").run()
    widget(at, "text_input", "pc_sp_url").set_value(URL).run()
    widget(at, "text_input", "pc_sp_word").set_value(CONFIRM_WORD)
    widget(at, "button", "pc_sp_save").click().run()
    return at


def test_microsoft_connection_secret_is_write_only_and_test_connection_works(ui):
    engine, _ = ui
    at = admin().run()
    assert not at.exception and "MOCK Microsoft Graph" in texts(at)
    widget(at, "text_input", "adm_ms_tenant").set_value(TENANT)
    widget(at, "text_input", "adm_ms_client").set_value(CLIENT)
    widget(at, "button", "adm_ms_save_ids").click().run()
    widget(at, "text_input", "adm_ms_secret").set_value(SECRET).run()
    widget(at, "button", "adm_ms_save_secret").click().run()
    assert not at.exception
    assert "Client secret: **set**" in texts(at) and SECRET not in texts(at)
    assert widget(at, "text_input", "adm_ms_secret").value == ""
    widget(at, "button", "adm_ms_test").click().run()
    assert any("MOCK sign-in ok" in plain(s.value) for s in at.success)
    with Session(engine) as s:
        assert s.get(ClientSetting, cs.MS_TENANT_ID).value == TENANT
        blob = " ".join(str(e.before_json) + str(e.after_json) + str(e.reason) for e in s.scalars(select(Event)))
    assert SECRET not in blob


def test_expiry_warning(ui):
    engine, _ = ui
    from datetime import date, timedelta

    at = admin().run()
    widget(at, "date_input", "adm_ms_expires").set_value(date.today() + timedelta(days=10)).run()
    widget(at, "button", "adm_ms_save_exp").click().run()
    assert "expires in" in texts(at)


def test_switch_to_sharepoint_needs_the_word_test_source_is_read_only_and_status_says_mock(ui):
    engine, _ = ui
    at = cm(PC_PAGE).run()
    widget(at, "radio", "pc_plan_type").set_value("SharePoint (MOCK)").run()
    widget(at, "text_input", "pc_sp_url").set_value(URL).run()
    n_events = len(Session(engine).scalars(select(Event)).all())
    widget(at, "button", "pc_sp_test").click().run()
    tiles = {m.label: m.value for m in at.metric}
    assert tiles["Would be added"] == "0" and tiles["Would be marked removed"] == "0"
    assert len(Session(engine).scalars(select(Event)).all()) == n_events
    widget(at, "button", "pc_sp_save").click().run()  # no word yet
    assert any(CONFIRM_WORD in plain(e.value) for e in at.error)
    widget(at, "text_input", "pc_sp_word").set_value(CONFIRM_WORD)
    widget(at, "button", "pc_sp_save").click().run()
    assert not at.exception
    with Session(engine) as s:
        assert s.get(ClientSetting, cs.PLAN_SOURCE_TYPE).value == "sharepoint"
        assert s.get(ClientSetting, cs.PLAN_SHAREPOINT_URL).value == URL
        settings = resolve_settings(s, get_settings())
    # the mock file has the same bytes as the local plan: no re-import, but the new location is recorded
    assert check_plan_source(engine, settings, CLOCK, now_real=1000.0) is None
    status = cm(STATUS).run()
    line = next(plain(c.value) for c in status.caption if "Plan source" in plain(c.value))
    assert "SharePoint (MOCK)" in line and "eTag" in line and "65 tasks" in line


def test_writeback_switch_needs_the_word(ui):
    engine, _ = ui
    at = configure_sharepoint()
    assert "Now: **off**" in texts(at)
    widget(at, "text_input", "pc_wb_word").set_value("yes please").run()
    widget(at, "button", "pc_wb_on").click().run()
    assert any(ENABLE_WORD in plain(e.value) for e in at.error)
    widget(at, "text_input", "pc_wb_word").set_value(ENABLE_WORD).run()
    widget(at, "button", "pc_wb_on").click().run()
    with Session(engine) as s:
        assert s.get(ClientSetting, cs.PLAN_WRITEBACK_ENABLED).value == "true"


def _external_edit(mock_file: Path, who_marker: str = "x") -> None:
    wb = openpyxl.load_workbook(mock_file)
    wb.worksheets[0].cell(row=2, column=3).value = f"Changed by a person {who_marker}"
    out = io.BytesIO()
    wb.save(out)
    mock_file.write_bytes(out.getvalue())


def test_external_change_warning_on_status_admin_and_dashboard_until_acknowledged(ui):
    """v0.27: Acknowledge moved from Status to Production Cutover; Status keeps the warning + a pointer (no button);
    the Admin sees the flag read-only."""
    engine, tmp = ui
    configure_sharepoint()
    with Session(engine) as s:
        settings = resolve_settings(s, get_settings())
    check_plan_source(engine, settings, CLOCK, now_real=1000.0)
    _external_edit(tmp / "mock" / "cutover_plan.xlsx")
    assert check_plan_source(engine, settings, CLOCK, now_real=2000.0) == "imported"
    status = cm(STATUS).run()
    assert any("changed OUTSIDE the agent" in plain(w.value) and "Mock user" in plain(w.value)
               and "Production Cutover page" in plain(w.value) for w in status.warning)
    assert not any(b.key == "status_ack_external" for b in status.button)
    assert "External change not yet acknowledged: **yes**" in texts(admin().run())
    pc = cm(PC_PAGE).run()
    assert any("changed OUTSIDE the agent" in plain(w.value) and "Mock user" in plain(w.value) for w in pc.warning)
    dash = cm(DASHBOARD).run()
    assert any("changed outside the agent" in plain(w.value) for w in dash.warning)
    lead = as_viewer(AppTest.from_file(DASHBOARD, default_timeout=30), "Leadership").run()
    assert not any("changed outside the agent" in plain(w.value) for w in list(lead.warning) + list(lead.error))
    widget(pc, "button", "pc_ack_external").click().run()
    assert not any("OUTSIDE the agent" in plain(w.value) for w in list(pc.warning) + list(pc.error))
    status = cm(STATUS).run()
    assert not any("OUTSIDE the agent" in plain(w.value) for w in list(status.warning) + list(status.error))
    assert "External change not yet acknowledged: **no**" in texts(admin().run())
    with Session(engine) as s:
        ack = s.scalars(select(Event).where(Event.event_type == "plan_external_change_acknowledged")).all()
    assert len(ack) == 1 and ack[0].actor == "ui:Cutover Manager"


def test_plan_page_and_test_lab_are_disabled_under_sharepoint(ui):
    configure_sharepoint()
    plan = cm(PLAN_PAGE).run()
    assert not plan.exception and any("comes from SharePoint" in plain(i.value) for i in plan.info)
    assert all(b.disabled for b in plan.button if b.label in ("Validate only", "Import plan"))
    lab = cm(LAB).run()
    assert not lab.exception
    assert widget(lab, "button", "lab_reload").disabled
    assert any("comes from SharePoint" in plain(c.value) for c in list(lab.caption) + list(lab.warning))


def test_mock_refused_outside_test_mode_is_shown(ui, monkeypatch):
    monkeypatch.setenv("DRY_RUN", "false")
    get_settings.cache_clear()
    at = admin().run()
    assert "Refused now: mock Graph is test-mode only" in texts(at)


def test_cutover_manager_cannot_open_admin(ui):
    at = cm(ADMIN_PAGE).run()
    assert not any(b.key == "adm_ms_save_secret" for b in at.button)
