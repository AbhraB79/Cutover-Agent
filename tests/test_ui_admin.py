"""v0.23 Admin tab (AppTest): separate password, Admin-only, branding on every page, allow-list upload."""

import ast
import io
from pathlib import Path

import pytest
import streamlit as st
from PIL import Image
from sqlalchemy import select
from sqlalchemy.orm import Session
from streamlit.testing.v1 import AppTest

from chat_helpers import T1, T2, T3, build
from cutover.config import get_settings
from cutover.db import AllowlistUpload, Event
from cutover.engine import allowlist as al
from cutover.engine.admin_access import ADMIN_VIEWER, admin_token
from cutover.engine.chat import KNOWN_TOOLS
from cutover.ui.guard import ADMIN_SESSION_KEY, SESSION_KEY, unlock_token
from cutover.ui.nav import PAGES, pages_for
from test_allowlist_parse import xlsx
from ui_helpers import as_viewer

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "cutover"
VIEWS = SRC / "ui" / "views"
ADMIN_PAGE, DASHBOARD, CHAT = str(VIEWS / "admin.py"), str(VIEWS / "dashboard.py"), str(VIEWS / "chat.py")
APP = str(SRC / "ui" / "app.py")
APW, CMPW = "admin-secret-pw", "test-admin-password"  # CMPW = conftest's UI_ADMIN_PASSWORD


@pytest.fixture
def ui(tmp_path, monkeypatch):
    engine, ro, _, _ = build(tmp_path)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'db.sqlite'}")
    monkeypatch.setenv("ALLOWLIST_EMAILS", f"{T1},{T2},{T3}")
    monkeypatch.setenv("CUTOVER_MANAGER_EMAIL", T2)
    monkeypatch.setenv("ADMIN_PASSWORD", APW)
    monkeypatch.setenv("FILE_STORE_DIR", str(tmp_path / "files"))
    get_settings.cache_clear()
    st.cache_resource.clear()
    st.cache_data.clear()
    yield engine
    engine.dispose()
    ro.dispose()
    get_settings.cache_clear()
    st.cache_resource.clear()
    st.cache_data.clear()


def admin(path: str = ADMIN_PAGE) -> AppTest:
    at = as_viewer(AppTest.from_file(path, default_timeout=30), ADMIN_VIEWER)
    at.session_state[ADMIN_SESSION_KEY] = admin_token(APW)
    return at


def denied(at: AppTest) -> bool:
    return any("Access denied" in e.value for e in at.error)


# --- nav: the Admin sees only the Admin tab; nobody else ever sees it --------------------------------------

BEFORE_V023 = {  # page lists per plan role before v0.23 (unchanged)
    "Assignee": ["Dashboard", "Chat", "Plan & Validation", "Readiness", "Audit log"],
    "Workstream Lead": ["Dashboard", "Chat", "Plan & Validation", "Readiness", "Audit log"],
    "Leadership": ["Dashboard", "Chat", "Plan & Validation", "Readiness", "Audit log"],
    "Cutover Manager": ["Dashboard", "Chat", "Status", "Plan & Validation", "Readiness", "Simulated Inbox",
                        "Simulated Teams", "Audit log", "Test lab"],
}
# v0.27 (deliberate change): the Cutover Manager also gets "Production Cutover", right after Status. No other role.
AFTER_V027 = {**BEFORE_V023, "Cutover Manager": ["Dashboard", "Chat", "Status", "Production Cutover",
                                                 "Plan & Validation", "Readiness", "Simulated Inbox",
                                                 "Simulated Teams", "Audit log", "Test lab"]}


def test_nav_admin_gets_only_the_admin_page_and_plan_roles_are_unchanged():
    assert [p.title for p in pages_for(ADMIN_VIEWER)] == ["Admin"]
    for role, titles in AFTER_V027.items():
        assert [p.title for p in pages_for(role)] == titles
    assert [p.title for p in pages_for("admin")] == BEFORE_V023["Assignee"]  # unknown -> least privilege
    assert [p.path for p in PAGES if p.admin_only] == ["views/admin.py"]


# --- the gate -----------------------------------------------------------------------------------------------


def test_admin_tab_locked_when_admin_password_is_not_set(ui, monkeypatch):
    monkeypatch.setenv("ADMIN_PASSWORD", "")
    get_settings.cache_clear()
    at = admin().run()
    assert denied(at) and any("ADMIN_PASSWORD is not set" in w.value for w in at.sidebar.warning)


def test_cutover_manager_cannot_open_the_admin_tab_even_unlocked(ui):
    at = as_viewer(AppTest.from_file(ADMIN_PAGE, default_timeout=30), "Cutover Manager", unlocked=True)
    at.session_state[ADMIN_SESSION_KEY] = admin_token(APW)  # even with an Admin token in the session
    assert denied(at.run())


def test_cutover_manager_unlock_does_not_unlock_admin(ui, monkeypatch):
    monkeypatch.setenv("ADMIN_PASSWORD", CMPW)  # even with equal passwords
    get_settings.cache_clear()
    at = as_viewer(AppTest.from_file(ADMIN_PAGE, default_timeout=30), ADMIN_VIEWER)
    at.session_state[SESSION_KEY] = unlock_token(CMPW)
    at.session_state[ADMIN_SESSION_KEY] = unlock_token(CMPW)  # a CM token copied into the Admin key
    assert denied(at.run())


def test_admin_unlock_does_not_unlock_cutover_manager(ui):
    at = as_viewer(AppTest.from_file(DASHBOARD, default_timeout=30), "Cutover Manager")
    at.session_state[ADMIN_SESSION_KEY] = admin_token(APW)
    at.run()
    assert not at.metric and any("admin password" in i.value for i in at.sidebar.info)


def test_other_roles_are_refused(ui):
    for role in ("Assignee", "Workstream Lead", "Leadership"):
        at = as_viewer(AppTest.from_file(ADMIN_PAGE, default_timeout=30), role, email=T1, stream="Basis")
        at.session_state[ADMIN_SESSION_KEY] = admin_token(APW)
        assert denied(at.run()), role


def test_password_form_unlocks_and_failures_are_audited(ui):
    at = as_viewer(AppTest.from_file(ADMIN_PAGE, default_timeout=30), ADMIN_VIEWER).run()
    assert denied(at)
    box = next(t for t in at.sidebar.text_input if "Admin password (Admin tab)" in t.label)
    box.input("wrong guess")
    next(b for b in at.sidebar.button if b.label == "Unlock Admin").click().run()
    assert any("Wrong password" in e.value for e in at.error)
    with Session(ui) as s:
        ev = s.scalars(select(Event).where(Event.event_type == "admin_unlock_failed")).one()
    assert "wrong guess" not in (ev.reason or "")
    box = next(t for t in at.sidebar.text_input if "Admin password (Admin tab)" in t.label)
    box.input(APW)
    next(b for b in at.sidebar.button if b.label == "Unlock Admin").click().run()
    assert not at.exception and not denied(at) and at.title[0].value == "Admin"


def test_admin_sees_no_task_data_and_no_chat(ui):
    at = admin(DASHBOARD).run()
    assert not at.metric and any("Pick a valid viewer" in i.value for i in at.info)
    at = admin(CHAT).run()
    assert not at.chat_input


def test_chat_has_no_admin_tool_and_imports_no_admin_module():
    for name in KNOWN_TOOLS:
        assert not any(w in name for w in ("admin", "secret", "setting", "allowlist", "allow_list", "brand"))
    chat_files = [SRC / "engine" / f for f in ("chat.py", "chat_guard.py", "leader_brief.py", "glossary.py",
                                               "queries.py")] + [VIEWS / "chat.py", SRC / "ui" / "chat_progress.py"]
    banned = {"cutover.engine.admin_access", "cutover.engine.client_settings", "cutover.engine.allowlist",
              "cutover.engine.branding", "cutover.adapters.secret_store", "cutover.adapters.file_store",
              "cutover.engine.plan_location", "cutover.adapters.plan_fetch", "cutover.engine.runtime_config",
              "cutover.engine.ms_connection", "cutover.adapters.graph_client", "cutover.adapters.graph_mock",
              "cutover.engine.plan_writeback", "cutover.engine.cm_access",  # v0.27
              "cutover.engine.schedule_shift"}  # v0.28
    for path in chat_files:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom):
                mods = {node.module or ""} | {f"{node.module}.{a.name}" for a in node.names}
            elif isinstance(node, ast.Import):
                mods = {a.name for a in node.names}
            else:
                continue
            assert not (mods & banned), (path.name, mods & banned)


# --- branding -----------------------------------------------------------------------------------------------


def _png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (30, 10), (0, 90, 160)).save(buf, format="PNG")
    return buf.getvalue()


def test_nothing_set_draws_no_branding(ui):
    from cutover.ui.branding import read_branding

    assert read_branding() == (None, None)
    at = as_viewer(AppTest.from_file(APP, default_timeout=30), "Leadership").run()
    assert not at.exception
    assert not any(m.value.startswith("**") for m in at.sidebar.markdown)


def test_admin_sets_name_and_logo_shown_on_every_page_then_removes_them(ui):
    at = admin().run()
    assert not at.exception
    at.text_input(key="adm_name").input("Acme <b>Corp</b>")
    at.button(key="adm_name_save").click().run()
    assert any("Client name saved" in s.value for s in at.success)
    at.file_uploader(key="adm_logo_file").set_value(("logo.png", _png(), "image/png"))
    at.run()
    at.button(key="adm_logo_save").click().run()
    assert any("Logo saved" in s.value for s in at.success)
    st.cache_data.clear()
    for role in ("Leadership", "Assignee"):
        page = as_viewer(AppTest.from_file(APP, default_timeout=30), role, email=T1).run()
        assert not page.exception
        names = [m.value for m in page.sidebar.markdown if "Acme" in m.value]
        assert names and "<b>" not in names[0]  # escaped plain text, never HTML
    at = admin().run()
    at.button(key="adm_name_remove").click().run()
    at.button(key="adm_logo_remove").click().run()
    from cutover.ui.branding import read_branding
    assert read_branding() == (None, None)


def test_logo_is_drawn_at_48_px(monkeypatch):
    """v0.26.1: the logo is one step above st.logo's largest preset; the name caption is unchanged."""
    from cutover.ui import branding as ui_branding
    calls = []
    monkeypatch.setattr(ui_branding, "read_branding", lambda: (None, b"png-bytes"))
    monkeypatch.setattr(ui_branding.st, "logo", lambda image, **kw: calls.append((image, kw)))
    ui_branding.render_branding()
    assert ui_branding.LOGO_HEIGHT_PX == 48
    assert calls == [(b"png-bytes", {"size": 48})]


def test_svg_logo_is_refused_in_the_ui(ui):
    at = admin().run()
    at.file_uploader(key="adm_logo_file").set_value(("logo.png", b"<svg xmlns='http://www.w3.org/2000/svg'/>",
                                                     "image/png"))
    at.run()
    at.button(key="adm_logo_save").click().run()
    assert any("PNG or JPG" in e.value for e in at.error)


# --- allow-list ---------------------------------------------------------------------------------------------


def _upload(at: AppTest, rows) -> AppTest:
    at.file_uploader(key="adm_al_file").set_value(("list.xlsx", xlsx(rows), "application/octet-stream"))
    at.run()
    at.button(key="adm_al_preview_btn").click().run()
    return at


def test_template_download_and_secrets_status_are_shown(ui):
    at = admin().run()
    assert not at.exception
    # v0.26: the first registered secret (Microsoft client secret) is listed by status only
    frames = [df.value for df in at.dataframe if "Secret" in df.value.columns]
    assert frames and list(frames[0]["Secret"]) == ["ms.client_secret"] and list(frames[0]["Status"]) == ["not set"]
    assert any("SECRETS_ENCRYPTION_KEY is not set" in w.value for w in at.warning)


def test_upload_preview_confirm_and_revert(ui):
    at = _upload(admin().run(), [["Email ID"], [T2], ["new@example.com"], ["bad"], [T2.upper()]])
    assert not at.exception
    tiles = {m.label: m.value for m in at.metric}
    assert tiles == {"Rows read": "4", "Valid": "2", "Invalid": "1", "Duplicates": "1", "Would be added": "1",
                     "Would be removed": "2"}
    with Session(ui) as s:
        assert s.scalars(select(AllowlistUpload)).all() == []  # nothing changes before Confirm
    confirm = at.button(key="adm_al_confirm")
    assert not confirm.disabled
    confirm.click().run()
    assert any("Allow-list replaced: 2" in s.value for s in at.success)
    with Session(ui) as s:
        eff = al.effective_allowlist(s, get_settings())
    assert eff.source == al.SOURCE_ADMIN and eff.emails == {T2, "new@example.com"}
    at.button(key="adm_al_revert").click().run()
    with Session(ui) as s:
        assert al.effective_allowlist(s, get_settings()).source == al.SOURCE_ENV


def test_cutover_manager_missing_needs_the_tick_before_confirm(ui):
    at = _upload(admin().run(), [["Email"], [T1]])
    assert any("CUTOVER_MANAGER_EMAIL" in w.value for w in at.warning)
    assert at.button(key="adm_al_confirm").disabled
    at.checkbox(key="adm_al_ack").check().run()
    assert not at.button(key="adm_al_confirm").disabled
    at.button(key="adm_al_confirm").click().run()
    with Session(ui) as s:
        assert al.effective_allowlist(s, get_settings()).emails == {T1}


def test_zero_valid_and_missing_header_are_refused_in_the_ui(ui):
    at = _upload(admin().run(), [["Email"], ["nope"]])
    assert any("no valid email address" in e.value for e in at.error)
    assert at.button(key="adm_al_confirm").disabled
    at = _upload(admin().run(), [["Mail"], [T1]])
    assert any('"Email Address"' in e.value for e in at.error)


def test_changing_the_file_drops_the_preview(ui):
    at = _upload(admin().run(), [["Email"], [T2]])
    assert at.button(key="adm_al_confirm")
    at.file_uploader(key="adm_al_file").set_value(("other.xlsx", xlsx([["Email"], [T3]]), "application/x"))
    at.run()
    assert not [b for b in at.button if b.key == "adm_al_confirm"]
