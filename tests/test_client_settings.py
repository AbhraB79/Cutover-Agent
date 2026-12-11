"""v0.23 client settings store: registry, precedence, validation, audit, Admin only."""

import json

import pytest
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.orm import Session

from cutover.config import Settings
from cutover.db import ClientSetting, Event, init_db, make_engine
from cutover.engine import client_settings as cs
from cutover.engine.admin_access import AdminAccessError, AdminActor, admin_token

PW = "admin-pw"


@pytest.fixture
def env(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'c.db'}")
    init_db(engine)
    yield engine, Settings(admin_password=SecretStr(PW)), AdminActor(token=admin_token(PW))
    engine.dispose()


def test_only_branding_plan_source_and_microsoft_keys_are_editable():
    """1a: branding; v0.24 (1b): the plan source keys (written only through engine/plan_location.py);
    v0.26 (1c): the non-secret Microsoft connection keys (engine/ms_connection.py)."""
    assert set(cs.EDITABLE) == {cs.BRANDING_NAME, cs.BRANDING_LOGO, cs.PLAN_SOURCE_TYPE, cs.PLAN_LOCATION,
                                cs.MS_TENANT_ID, cs.MS_CLIENT_ID, cs.MS_SECRET_EXPIRES,
                                cs.PLAN_SHAREPOINT_URL, cs.PLAN_POLL_SECONDS, cs.PLAN_WRITEBACK_ENABLED}


def test_no_editable_key_maps_onto_a_protected_setting():
    assert {"dry_run", "mail_provider", "allowlist_emails", "admin_password", "secrets_encryption_key",
            "max_outbound_per_hour", "confidence_threshold"} <= cs.PROTECTED
    assert cs.PROTECTED <= set(Settings.model_fields)  # no typo hides a field
    for spec in cs.EDITABLE.values():
        assert spec.env_field not in cs.PROTECTED
        assert spec.key not in cs.PROTECTED and spec.key.replace(".", "_") not in cs.PROTECTED


def test_precedence_db_over_env_over_default():
    v = cs.validate_name
    assert cs.resolve("DB", "ENV", "DEF", v) == "DB"
    assert cs.resolve(None, "ENV", "DEF", v) == "ENV"
    assert cs.resolve(None, None, "DEF", v) == "DEF"
    assert cs.resolve(None, "", None, v) is None
    assert cs.resolve("\x00bad", "ENV", "DEF", v) == "ENV"  # an invalid DB value is ignored


@pytest.mark.parametrize("bad", ["", "   ", "x" * 61, "a\x00b", "a‮b", "line\nbreak"])
def test_name_validation_refuses(bad):
    with pytest.raises(cs.SettingError):
        cs.validate_name(bad)


def test_name_is_normalised():
    assert cs.validate_name("  Acme   Corp  ") == "Acme Corp"
    assert cs.validate_name("x" * 60) == "x" * 60


def test_nothing_set_reads_as_none(env):
    engine, settings, _ = env
    with Session(engine) as s:
        assert cs.get_value(s, settings, cs.BRANDING_NAME) is None
        assert cs.get_value(s, settings, cs.BRANDING_LOGO) is None


def test_set_and_clear_are_audited_with_actor_and_before_after(env):
    engine, settings, admin = env
    with Session(engine) as s, s.begin():
        assert cs.set_value(s, admin, settings, cs.BRANDING_NAME, " Acme ") == "Acme"
    with Session(engine) as s, s.begin():
        cs.set_value(s, admin, settings, cs.BRANDING_NAME, "Acme")  # unchanged: no new event
        cs.set_value(s, admin, settings, cs.BRANDING_NAME, "Beta")
    with Session(engine) as s, s.begin():
        assert cs.clear_value(s, admin, settings, cs.BRANDING_NAME) == "Beta"
    with Session(engine) as s:
        assert cs.get_value(s, settings, cs.BRANDING_NAME) is None
        evs = s.scalars(select(Event).where(Event.event_type == "client_setting_changed")).all()
    assert [(json.loads(e.before_json)["value"], json.loads(e.after_json)["value"]) for e in evs] == \
        [(None, "Acme"), ("Acme", "Beta"), ("Beta", None)]
    assert {e.actor for e in evs} == {"ui:Admin"} and {e.entity_id for e in evs} == {cs.BRANDING_NAME}


def test_unknown_key_and_invalid_value_are_refused(env):
    engine, settings, admin = env
    with Session(engine) as s:
        with pytest.raises(cs.SettingError):
            cs.set_value(s, admin, settings, "dry_run", "false")
        with pytest.raises(cs.SettingError):
            cs.get_value(s, settings, "mail_provider")
        with pytest.raises(cs.SettingError):
            cs.set_value(s, admin, settings, cs.BRANDING_LOGO, "../../etc/passwd")


def test_writes_need_a_verified_admin(env):
    engine, settings, _ = env
    with Session(engine) as s:
        for bad in (None, AdminActor(token="forged")):
            with pytest.raises(AdminAccessError):
                cs.set_value(s, bad, settings, cs.BRANDING_NAME, "X")
            with pytest.raises(AdminAccessError):
                cs.clear_value(s, bad, settings, cs.BRANDING_NAME)
        assert s.scalars(select(ClientSetting)).all() == []


def test_a_bad_db_row_is_ignored(env):
    engine, settings, _ = env
    with Session(engine) as s, s.begin():
        s.add(ClientSetting(key=cs.BRANDING_LOGO, value="../x.svg", updated_by="x",
                            updated_utc=__import__("datetime").datetime(2026, 1, 1)))
    with Session(engine) as s:
        assert cs.get_value(s, settings, cs.BRANDING_LOGO) is None
