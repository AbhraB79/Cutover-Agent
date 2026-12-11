"""v0.27 separation of duties: the Cutover Manager writers refuse the Admin, the Admin writers refuse the
Cutover Manager, tokens never cross, audit events carry the right actor."""

from datetime import UTC, datetime

import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.orm import Session

from cutover.adapters import secret_store
from cutover.adapters.file_store import LocalFileStore
from cutover.config import Settings
from cutover.db import ClientSetting, Event, init_db, make_engine, set_state
from cutover.engine import allowlist as al
from cutover.engine import branding
from cutover.engine import client_settings as cs
from cutover.engine import ms_connection as mc
from cutover.engine import plan_location as pl
from cutover.engine import plan_writeback as wbk
from cutover.engine.access import Principal, Role
from cutover.engine.admin_access import AdminAccessError, AdminActor, admin_token, require_admin
from cutover.engine.cm_access import (
    CutoverManagerAccessError,
    CutoverManagerActor,
    cm_token,
    require_cutover_manager,
    verify_token,
)
from cutover.ui.guard import unlock_token
from plan_helpers import FixedClock

APW, CMPW = "admin-pw-1", "cm-pw-1"
CLOCK = FixedClock(datetime(2026, 6, 1, 8, 0, tzinfo=UTC))
CM_KEYS = {cs.PLAN_SOURCE_TYPE, cs.PLAN_LOCATION, cs.PLAN_SHAREPOINT_URL, cs.PLAN_POLL_SECONDS,
           cs.PLAN_WRITEBACK_ENABLED}
ADMIN_KEYS = {cs.BRANDING_NAME, cs.BRANDING_LOGO, cs.MS_TENANT_ID, cs.MS_CLIENT_ID, cs.MS_SECRET_EXPIRES}


@pytest.fixture
def env(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'db.sqlite'}")
    init_db(engine)
    folder = tmp_path / "plan"
    folder.mkdir()
    (folder / "cutover_plan.xlsx").write_bytes(b"")
    settings = Settings(admin_password=SecretStr(APW), ui_admin_password=SecretStr(CMPW),
                        secrets_encryption_key=SecretStr(Fernet.generate_key().decode()),
                        plan_path=str(folder / "cutover_plan.xlsx"), file_store_dir=str(tmp_path / "files"))
    yield engine, settings, AdminActor(token=admin_token(APW)), CutoverManagerActor(token=cm_token(CMPW))
    engine.dispose()


def _bad_cms(settings_pw: str = CMPW):
    """Everything that is not a verified Cutover Manager."""
    return (None, "Cutover Manager", Principal(Role.CUTOVER_MANAGER), Principal(Role.LEADERSHIP),
            AdminActor(token=admin_token(APW)), CutoverManagerActor(token="forged"),
            CutoverManagerActor(token=cm_token("old-password")), CutoverManagerActor(token=admin_token(CMPW)))


# --- the actor itself -------------------------------------------------------------------------------------


def test_verified_cutover_manager_and_audit_actor(env):
    _, settings, _, cm = env
    assert require_cutover_manager(cm, settings).audit_actor == "ui:Cutover Manager"
    assert cm_token(CMPW) == unlock_token(CMPW)  # the UI session token IS the engine token


def test_everything_else_is_refused(env):
    _, settings, _, _ = env
    for bad in _bad_cms():
        with pytest.raises(CutoverManagerAccessError):
            require_cutover_manager(bad, settings)


def test_empty_ui_admin_password_fails_closed():
    s = Settings(ui_admin_password=SecretStr(""))
    assert verify_token(cm_token(""), s) is None
    with pytest.raises(CutoverManagerAccessError):
        require_cutover_manager(CutoverManagerActor(token=cm_token("")), s)


def test_tokens_never_cross_even_with_equal_passwords():
    s = Settings(admin_password=SecretStr("same"), ui_admin_password=SecretStr("same"))
    with pytest.raises(AdminAccessError):
        require_admin(CutoverManagerActor(token=cm_token("same")), s)
    with pytest.raises(AdminAccessError):
        require_admin(AdminActor(token=cm_token("same")), s)  # a CM token dressed up as Admin
    with pytest.raises(CutoverManagerAccessError):
        require_cutover_manager(AdminActor(token=admin_token("same")), s)
    with pytest.raises(CutoverManagerAccessError):
        require_cutover_manager(CutoverManagerActor(token=admin_token("same")), s)


def test_actor_repr_never_shows_the_token():
    assert cm_token(CMPW) not in repr(CutoverManagerActor(token=cm_token(CMPW)))


# --- key owners --------------------------------------------------------------------------------------------


def test_every_key_has_exactly_one_owner():
    assert {k for k, v in cs.EDITABLE.items() if v.owner == cs.OWNER_CM} == CM_KEYS
    assert {k for k, v in cs.EDITABLE.items() if v.owner == cs.OWNER_ADMIN} == ADMIN_KEYS
    assert CM_KEYS | ADMIN_KEYS == set(cs.EDITABLE)


def test_a_verified_actor_of_the_other_side_is_refused_on_every_key(env):
    engine, settings, admin, cm = env
    with Session(engine) as s:
        for key in CM_KEYS:
            with pytest.raises(cs.SettingError):
                cs.set_value(s, admin, settings, key, "x")
            with pytest.raises(cs.SettingError):
                cs.clear_value(s, admin, settings, key)
        for key in ADMIN_KEYS:
            with pytest.raises(cs.SettingError):
                cs.set_plan_value(s, cm, settings, key, "x")
            with pytest.raises(cs.SettingError):
                cs.clear_plan_value(s, cm, settings, key)
        assert s.scalars(select(ClientSetting)).all() == []


# --- Cutover Manager writers refuse everyone else (incl. a verified Admin) ---------------------------------


def _cm_writer_calls(s, engine, settings, who):  # noqa: ANN001
    return [
        lambda: cs.set_plan_value(s, who, settings, cs.PLAN_POLL_SECONDS, "120"),
        lambda: cs.clear_plan_value(s, who, settings, cs.PLAN_POLL_SECONDS),
        lambda: pl.set_location(s, who, settings, "cutover_plan.xlsx"),
        lambda: pl.clear_location(s, who, settings),
        lambda: pl.probe_location(s, who, settings, "cutover_plan.xlsx"),
        lambda: pl.set_source(s, who, settings, "local"),
        lambda: pl.set_poll_seconds(s, who, settings, "120"),
        lambda: pl.probe_sharepoint(s, who, settings, "https://contoso.sharepoint.com/sites/x/Docs/p.xlsx"),
        lambda: wbk.set_writeback(s, who, settings, False),
        lambda: wbk.acknowledge_external_change(engine, who, settings, clock=CLOCK),
    ]


def test_cutover_manager_writers_refuse_admin_and_everyone_else(env):
    engine, settings, _, _ = env
    with Session(engine) as s, s.begin():
        set_state(s, wbk.EXTERNAL_KEY, '{"label": "p.xlsx", "acknowledged": false}')
    for bad in _bad_cms():
        with Session(engine) as s:
            for call in _cm_writer_calls(s, engine, settings, bad):
                with pytest.raises(CutoverManagerAccessError):
                    call()
    with Session(engine) as s:
        assert s.scalars(select(ClientSetting)).all() == []
        assert not wbk.external_change(s).acknowledged


def test_cutover_manager_writers_refuse_when_ui_admin_password_is_empty(env):
    engine, settings, _, cm = env
    empty = settings.model_copy(update={"ui_admin_password": SecretStr("")})
    with Session(engine) as s:
        for call in _cm_writer_calls(s, engine, empty, cm):
            with pytest.raises(CutoverManagerAccessError):
                call()


def test_acknowledge_is_audited_as_the_cutover_manager(env):
    engine, settings, _, cm = env
    with Session(engine) as s, s.begin():
        set_state(s, wbk.EXTERNAL_KEY, '{"label": "p.xlsx", "acknowledged": false}')
    assert wbk.acknowledge_external_change(engine, cm, settings, clock=CLOCK) is True
    with Session(engine) as s:
        ev = s.scalars(select(Event).where(Event.event_type == "plan_external_change_acknowledged")).one()
    assert ev.actor == "ui:Cutover Manager"


# --- Admin writers refuse a verified Cutover Manager --------------------------------------------------------


def test_admin_writers_refuse_a_verified_cutover_manager(env):
    engine, settings, _, cm = env
    store = LocalFileStore(settings.file_store_dir)
    sstore = secret_store.DbSecretStore(engine, settings)
    preview = None  # never reached: require_admin is the first statement (tests/test_admin_access.py)
    calls = [
        lambda s: cs.set_value(s, cm, settings, cs.BRANDING_NAME, "X"),
        lambda s: cs.clear_value(s, cm, settings, cs.BRANDING_NAME),
        lambda s: sstore.set(cm, "ms.client_secret", "v"),
        lambda s: sstore.clear(cm, "ms.client_secret"),
        lambda s: al.apply_upload(s, cm, settings, preview, acknowledged_cm_missing=True),
        lambda s: al.revert_to_env(s, cm, settings),
        lambda s: branding.set_logo(engine, cm, settings, store, b"x"),
        lambda s: branding.remove_logo(engine, cm, settings, store),
        lambda s: branding.set_name(engine, cm, settings, "X"),
        lambda s: branding.remove_name(engine, cm, settings),
        lambda s: mc.set_setting(s, cm, settings, cs.MS_TENANT_ID, "contoso.onmicrosoft.com"),
        lambda s: mc.clear_setting(s, cm, settings, cs.MS_TENANT_ID),
        lambda s: mc.set_secret(engine, cm, settings, "v"),
        lambda s: mc.clear_secret(engine, cm, settings),
        lambda s: mc.check_connection(engine, cm, settings),
    ]
    with Session(engine) as s:
        for call in calls:
            with pytest.raises(AdminAccessError):
                call(s)
        assert s.scalars(select(ClientSetting)).all() == []
        assert s.scalars(select(Event)).all() == []


# --- audit actors -------------------------------------------------------------------------------------------


def test_audit_events_carry_the_right_actor_and_reason(env):
    engine, settings, admin, cm = env
    with Session(engine) as s, s.begin():
        pl.set_poll_seconds(s, cm, settings, "120")
        cs.set_value(s, admin, settings, cs.BRANDING_NAME, "Acme")
    with Session(engine) as s:
        rows = {e.entity_id: e for e in s.scalars(select(Event).where(Event.event_type == "client_setting_changed"))}
        assert rows[cs.PLAN_POLL_SECONDS].actor == "ui:Cutover Manager"
        assert rows[cs.PLAN_POLL_SECONDS].reason == "changed on the Production Cutover page"
        assert rows[cs.BRANDING_NAME].actor == "ui:Admin"
        assert rows[cs.BRANDING_NAME].reason == "changed in the Admin tab"
        assert s.get(ClientSetting, cs.PLAN_POLL_SECONDS).updated_by == "ui:Cutover Manager"
