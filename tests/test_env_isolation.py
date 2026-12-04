"""The suite never sees the developer's .env (see tests/conftest.py).

docker compose injects .env into the containers; conftest.pytest_configure strips every
Settings variable before any test module is imported, and an autouse fixture refuses any
database under /data. These tests prove both, and never print a value.
"""

import os

import pytest

from conftest import SETTINGS_ENV, strip_settings_env
from cutover.config import Settings, get_settings
from cutover.db import make_engine


def test_no_settings_variable_leaks_into_tests():
    leaked = sorted(k for k in os.environ if k.upper() in SETTINGS_ENV and k != "UI_ADMIN_PASSWORD")  # set by conftest
    assert leaked == []  # names only, never values


def test_defaults_are_the_safe_ones():
    s = Settings()
    assert s.timezone == "Asia/Kolkata" and s.dry_run is True
    assert (s.mail_provider, s.chat_provider) == ("mock", "mock")
    assert (s.no_response_minutes, s.reminder_interval_min, s.escalation_step_min) == (20, 30, 30)
    assert (s.teams_chat_overdue_min, s.forecast_slip_threshold_min) == (30, 30)
    assert s.cutover_start is None and s.cutover_manager_email == "" and s.allowlist_emails == []
    assert not s.anthropic_api_key.get_secret_value() and not s.mail_password.get_secret_value()


def test_strip_removes_dotenv_like_values_in_any_case():
    fake = {"TIMEZONE": "America/New_York", "no_response_minutes": "10", "Cutover_Start": "2026-12-03T18:00",
            "PATH": "/usr/bin"}
    assert strip_settings_env(fake) == ["Cutover_Start", "TIMEZONE", "no_response_minutes"]
    assert fake == {"PATH": "/usr/bin"}


def test_new_settings_fields_are_covered_automatically():
    assert {f.upper() for f in Settings.model_fields} == SETTINGS_ENV


def test_real_database_is_refused():
    with pytest.raises(AssertionError, match="real database"):
        make_engine("sqlite:////data/cutover.db")
    with pytest.raises(AssertionError, match="real database"):
        make_engine(get_settings().database_url)  # the default URL, when a test forgets to set one


def test_tmp_databases_still_work(tmp_path):
    (tmp_path / "data").mkdir()
    make_engine(f"sqlite:///{tmp_path}/data/x.db").dispose()  # a 'data' folder elsewhere is fine
